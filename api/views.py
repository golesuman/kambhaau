"""DRF views for the /api/v1 contract (thin: validate -> managers/services -> serialize).

Ingestion uploads create a job + outbox event in one transaction and return
202; a worker completes extraction asynchronously. Protected writes accept an
optional ``Idempotency-Key`` header via ``IdempotentWriteMixin``.
"""

from __future__ import annotations

import uuid
from typing import Any

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, router, transaction
from rest_framework import status
from rest_framework.exceptions import NotFound, UnsupportedMediaType
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api.exceptions import PayloadTooLarge, UnprocessableEntity
from api.permissions import RequireAdmin
from api.responses import success
from api.serializers import (
    BasketOptimizeRequestSerializer,
    BasketOptimizeResponseSerializer,
    ConfirmRequestSerializer,
    IngestImageFormSerializer,
    IngestJobSerializer,
    IngestVoiceFormSerializer,
    ManualPriceEntrySerializer,
    NearbyShopsQuerySerializer,
    SearchQuerySerializer,
    SearchResponseSerializer,
    ShopCreateSerializer,
    ShopOutSerializer,
)
from catalog.models import CanonicalProduct, IngestionJob, Shop, ShopPrice, User
from idempotency.enums import IdempotencyScope
from idempotency.mixins import IdempotentWriteMixin
from outbox.enums import OutboxAggregateType, OutboxEventType
from outbox.models import OutboxEvent
from outbox.relay import schedule_outbox_dispatch
from services.ingest import (
    ConfirmFieldError,
    ConfirmResolution,
    confirm_job,
    stage_candidates,
)
from services.job_store import InputType, create_job, get_job
from services.optimizer import (
    BasketItemRequest,
    BasketRequest,
    candidate_radius_km,
    fallback_route,
    optimize_basket,
)
from services.osrm_client import OSRMRouter
from services.search_cache import search_cache
from services.search_service import SearchResponse, SearchResult


def _uuid_str(value: uuid.UUID | str | None) -> str | None:
    if value is None:
        return None
    return str(value)


class HealthView(APIView):
    authentication_classes: list[Any] = []
    permission_classes = [AllowAny]

    def get(self, request: Any) -> Response:
        return Response({"status": "ok"})


class SearchView(APIView):
    def get(self, request: Any) -> Response:
        query = SearchQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        q = params["q"]
        lat = params.get("lat")
        lng = params.get("lng")
        radius_km = params.get("radius_km")
        limit = params.get("limit", 20)

        cache_key = (q, lat, lng, radius_km, limit)
        cached = search_cache.get(cache_key)
        if cached is not None:
            return success(SearchResponseSerializer(cached).data)

        near_ids: list[Any] | None = None
        if lat is not None and lng is not None:
            radius = candidate_radius_km(
                radius_km or settings.DEFAULT_RADIUS_KM, "motorbike"
            )
            near_ids = [
                shop.id
                for shop in Shop.objects.active().nearby(lat, lng, radius)
            ]

        scored = CanonicalProduct.objects.search_ranked(q, limit)
        lowest: dict[str, float] = {}
        if near_ids is not None and scored:
            # Price rows are fetched only for the final page of hits and the
            # candidate shops -- not the entire catalog.
            page_product_ids = [product.id for _score, product in scored]
            lowest = (
                ShopPrice.objects.available()
                .for_shops(near_ids)
                .for_products(page_product_ids)
                .lowest_per_product()
            )

        response = SearchResponse(
            query=q,
            results=tuple(
                SearchResult(
                    id=str(product.id),
                    name_en=product.name_en,
                    name_ne=product.name_ne,
                    brand=product.brand,
                    category=product.category,
                    unit_value=float(product.unit_value),
                    unit_type=product.unit_type,
                    score=round(score, 3),
                    min_nearby_price_npr=lowest.get(str(product.id)),
                )
                for score, product in scored
            ),
        )
        search_cache.set(cache_key, response)
        return success(SearchResponseSerializer(response).data)


class NearbyShopsView(APIView):
    def get(self, request: Any) -> Response:
        query = NearbyShopsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        shops = Shop.objects.active().nearby(
            params["lat"], params["lng"], params["radius_km"]
        )
        return success({"shops": ShopOutSerializer(shops, many=True).data})


class RegisterShopView(IdempotentWriteMixin, APIView):
    permission_classes = [RequireAdmin]
    idempotency_scope = IdempotencyScope.SHOPS_CREATE

    def idempotency_payload(self, request: Any) -> Any:
        serializer = ShopCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def post(self, request: Any) -> Response:
        serializer = ShopCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        owner_id = data.get("owner_id")
        if owner_id is not None and not (
            User.objects.using("default").filter(pk=owner_id).exists()
        ):
            raise DRFValidationError({"owner_id": "owner not found"})
        shop = Shop.objects.register(
            name=data["name"],
            ward_or_area=data.get("ward_or_area"),
            lat=data["lat"],
            lng=data["lng"],
            owner_id=owner_id,
        )
        return success(
            ShopOutSerializer(shop).data, status=status.HTTP_201_CREATED
        )


class OptimizeBasketView(APIView):
    def post(self, request: Any) -> Response:
        serializer = BasketOptimizeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        payload = BasketRequest(
            user_lat=data["user_lat"],
            user_lng=data["user_lng"],
            radius_km=data["radius_km"],
            travel_mode=data["travel_mode"],
            allow_split_stops=data["allow_split_stops"],
            items=[
                BasketItemRequest(product_id=str(item["product_id"]), qty=item["qty"])
                for item in data["items"]
            ],
        )
        radius = candidate_radius_km(payload.radius_km, payload.travel_mode)
        shops = Shop.objects.active().nearby(
            payload.user_lat, payload.user_lng, radius
        )
        product_ids = [item.product_id for item in payload.items]
        products = (
            CanonicalProduct.objects.by_ids(product_ids).execute_or_fallback()
        )
        prices = (
            ShopPrice.objects.for_basket(
                product_ids=product_ids, shop_ids=[shop.id for shop in shops]
            ).execute_or_fallback()
        )
        products_by_id = {str(product.id): product for product in products}
        if settings.ROUTING_PROVIDER == "osrm":
            with OSRMRouter() as router:
                result = optimize_basket(
                    payload,
                    shops,
                    products_by_id,
                    prices,
                    router.route,
                    staleness_days=settings.STALENESS_DAYS,
                )
        else:
            result = optimize_basket(
                payload,
                shops,
                products_by_id,
                prices,
                fallback_route,
                staleness_days=settings.STALENESS_DAYS,
            )
        return success(BasketOptimizeResponseSerializer(result).data)


class ManualPricesView(IdempotentWriteMixin, APIView):
    permission_classes = [RequireAdmin]
    idempotency_scope = IdempotencyScope.PRICES_MANUAL

    def idempotency_payload(self, request: Any) -> Any:
        serializer = ManualPriceEntrySerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def post(self, request: Any) -> Response:
        serializer = ManualPriceEntrySerializer(data=request.data, many=True)
        serializer.is_valid(raise_exception=True)
        entries = [
            {
                "shop_id": entry["shop_id"],
                "product_id": entry["product_id"],
                "price_npr": entry["price_npr"],
                "source_type": entry["source_type"],
                "submitted_by": entry.get("submitted_by"),
            }
            for entry in serializer.validated_data
        ]
        self._validate_references(entries)
        ids = ShopPrice.objects.bulk_upsert_with_history(entries)
        return success({"updated": len(ids), "price_ids": ids})

    @staticmethod
    def _validate_references(entries: list[dict[str, Any]]) -> None:
        """Field-level 422s for unknown shops/products (primary reads, no SQL leak)."""
        shop_ids = {entry["shop_id"] for entry in entries}
        product_ids = {entry["product_id"] for entry in entries}
        existing_shops = set(
            Shop.objects.using("default")
            .filter(pk__in=shop_ids)
            .values_list("pk", flat=True)
        )
        existing_products = set(
            CanonicalProduct.objects.using("default")
            .filter(pk__in=product_ids)
            .values_list("pk", flat=True)
        )
        errors: list[dict[str, str]] = []
        for entry in entries:
            entry_errors: dict[str, str] = {}
            if entry["shop_id"] not in existing_shops:
                entry_errors["shop_id"] = "shop not found"
            if entry["product_id"] not in existing_products:
                entry_errors["product_id"] = "product not found"
            errors.append(entry_errors)
        if any(errors):
            raise DRFValidationError(errors)


def _read_upload(upload: Any, allowed: frozenset[str]) -> bytes:
    content_type = (upload.content_type or "").split(";")[0].strip()
    accepted = set(allowed)
    if settings.ALLOW_INSECURE_DEV:
        accepted |= {"application/octet-stream", "application/json"}
    if content_type not in accepted:
        raise UnsupportedMediaType(
            f"unsupported upload type: {content_type or 'unknown'}"
        )
    payload = upload.read(settings.MAX_UPLOAD_BYTES + 1)
    if len(payload) > settings.MAX_UPLOAD_BYTES:
        raise PayloadTooLarge("upload too large")
    return payload


def _existing_shop_id(form_data: dict[str, Any]) -> str | None:
    shop_id = _uuid_str(form_data.get("shop_id"))
    if shop_id is None:
        return None
    if not Shop.objects.using("default").filter(pk=shop_id).exists():
        raise DRFValidationError({"shop_id": "shop not found"})
    return shop_id


def _accept_upload(
    request: Any,
    *,
    input_type: InputType | str,
    shop_id: str | None,
    allowed: frozenset[str],
) -> Response:
    upload = request.FILES.get("file")
    if upload is None:
        raise DRFValidationError({"file": "No file was submitted."})
    payload = _read_upload(upload, allowed)
    # Decode + pre-redact in request memory (raw bytes stay in this request
    # only); the worker validates/matches the staged candidates later.
    candidates = stage_candidates(payload)
    write_db = router.db_for_write(IngestionJob) or DEFAULT_DB_ALIAS
    with transaction.atomic(using=write_db):
        job = create_job(
            input_type=input_type,
            shop_id=shop_id,
            pending_input=candidates,
            using=write_db,
        )
        OutboxEvent.objects.using(write_db).enqueue(
            OutboxEventType.INGESTION_REQUESTED,
            OutboxAggregateType.INGESTION_JOB,
            job.id,
            {"job_id": str(job.id)},
            dedupe_key=f"ingestion.requested:{job.id}",
        )
    # Local/test eager mode runs one relay pass now; production rows stay
    # pending for the relay service to publish to Celery.
    schedule_outbox_dispatch()
    return success(
        {"job_id": str(job.id), "status": "pending"},
        status=status.HTTP_202_ACCEPTED,
    )


class IngestVoiceView(APIView):
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request: Any) -> Response:
        form = IngestVoiceFormSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return _accept_upload(
            request,
            input_type=InputType.VOICE,
            shop_id=_existing_shop_id(form.validated_data),
            allowed=settings.ALLOWED_AUDIO_TYPES,
        )


class IngestImageView(APIView):
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request: Any) -> Response:
        form = IngestImageFormSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return _accept_upload(
            request,
            input_type=form.validated_data["input_type"],
            shop_id=_existing_shop_id(form.validated_data),
            allowed=settings.ALLOWED_IMAGE_TYPES,
        )


class IngestJobView(APIView):
    def get(self, request: Any, job_id: str) -> Response:
        job = get_job(job_id)
        if job is None:
            raise NotFound("job not found")
        return success(IngestJobSerializer(job).data)


class ConfirmIngestJobView(IdempotentWriteMixin, APIView):
    permission_classes = [RequireAdmin]
    idempotency_scope = IdempotencyScope.INGEST_CONFIRM

    def idempotency_payload(self, request: Any) -> Any:
        serializer = ConfirmRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def post(self, request: Any, job_id: str) -> Response:
        serializer = ConfirmRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        requested_shop_id = _uuid_str(data.get("shop_id"))
        resolutions = [
            ConfirmResolution(
                item_index=entry["item_index"],
                canonical_product_id=str(entry["canonical_product_id"]),
            )
            for entry in data.get("resolutions", [])
        ]
        if requested_shop_id is not None:
            job_before = get_job(job_id)
            if job_before is None:
                raise NotFound("job not found")
            # Field-level 422 when the job lacks a shop and the payload supplies
            # an unknown one. Jobs that already have a shop check equality (or
            # replay as completed) inside confirm_job.
            if job_before.shop_id is None and not (
                Shop.objects.using("default").filter(pk=requested_shop_id).exists()
            ):
                raise DRFValidationError({"shop_id": "shop not found"})
        try:
            job = confirm_job(job_id, resolutions, shop_id=requested_shop_id)
        except KeyError as exc:
            raise NotFound("job not found") from exc
        except ConfirmFieldError as exc:
            if exc.field:
                raise DRFValidationError({exc.field: str(exc)}) from exc
            raise UnprocessableEntity(str(exc)) from exc
        except ValueError as exc:
            raise UnprocessableEntity(str(exc)) from exc
        return success(IngestJobSerializer(job).data)
