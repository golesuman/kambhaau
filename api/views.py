"""DRF views for the /api/v1 contract (sync; thin: validate -> managers/services -> serialize)."""

from __future__ import annotations

import tempfile
import uuid
from typing import Any

from django.conf import settings
from rest_framework import status
from rest_framework.exceptions import NotFound, UnsupportedMediaType
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from api.exceptions import PayloadTooLarge, UnprocessableEntity
from api.permissions import RequireAdmin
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
from catalog.models import CanonicalProduct, Shop, ShopPrice
from services.ingest import ConfirmResolution, confirm_job, run_now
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
            return Response(SearchResponseSerializer(cached).data)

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
        return Response(SearchResponseSerializer(response).data)


class NearbyShopsView(APIView):
    def get(self, request: Any) -> Response:
        query = NearbyShopsQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        shops = Shop.objects.active().nearby(
            params["lat"], params["lng"], params["radius_km"]
        )
        return Response({"shops": ShopOutSerializer(shops, many=True).data})


class RegisterShopView(APIView):
    permission_classes = [RequireAdmin]

    def post(self, request: Any) -> Response:
        serializer = ShopCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        shop = Shop.objects.register(
            name=data["name"],
            ward_or_area=data.get("ward_or_area"),
            lat=data["lat"],
            lng=data["lng"],
            owner_id=data.get("owner_id"),
        )
        return Response(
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
        route = (
            OSRMRouter().route
            if settings.ROUTING_PROVIDER == "osrm"
            else fallback_route
        )
        result = optimize_basket(
            payload,
            shops,
            {str(product.id): product for product in products},
            prices,
            route,
            staleness_days=settings.STALENESS_DAYS,
        )
        return Response(BasketOptimizeResponseSerializer(result).data)


class ManualPricesView(APIView):
    permission_classes = [RequireAdmin]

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
        ids = ShopPrice.objects.bulk_upsert_with_history(entries)
        return Response({"updated": len(ids), "price_ids": ids})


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


def _write_temp_file(payload: bytes) -> str:
    with tempfile.NamedTemporaryFile(prefix="kambhaau-", delete=False) as handle:
        handle.write(payload)
        return handle.name


def _accept_upload(
    request: Any,
    *,
    input_type: InputType,
    shop_id: str | None,
    allowed: frozenset[str],
) -> Response:
    upload = request.FILES.get("file")
    if upload is None:
        raise DRFValidationError({"file": "No file was submitted."})
    payload = _read_upload(upload, allowed)
    job = create_job(
        input_type=input_type,
        raw_payload=payload,
        shop_id=shop_id,
        temp_path=_write_temp_file(payload),
    )
    run_now(job.job_id)
    return Response(
        {"job_id": job.job_id, "status": "pending"},
        status=status.HTTP_202_ACCEPTED,
    )


class IngestVoiceView(APIView):
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request: Any) -> Response:
        form = IngestVoiceFormSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return _accept_upload(
            request,
            input_type="voice",
            shop_id=_uuid_str(form.validated_data.get("shop_id")),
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
            shop_id=_uuid_str(form.validated_data.get("shop_id")),
            allowed=settings.ALLOWED_IMAGE_TYPES,
        )


class IngestJobView(APIView):
    def get(self, request: Any, job_id: str) -> Response:
        job = get_job(job_id)
        if job is None:
            raise NotFound("job not found")
        return Response(IngestJobSerializer(job).data)


class ConfirmIngestJobView(APIView):
    permission_classes = [RequireAdmin]

    def post(self, request: Any, job_id: str) -> Response:
        serializer = ConfirmRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        resolutions = [
            ConfirmResolution(
                item_index=entry["item_index"],
                canonical_product_id=str(entry["canonical_product_id"]),
            )
            for entry in serializer.validated_data.get("resolutions", [])
        ]
        try:
            confirm_job(job_id, resolutions)
        except KeyError as exc:
            raise NotFound("job not found") from exc
        except ValueError as exc:
            raise UnprocessableEntity(str(exc)) from exc
        job = get_job(job_id)
        if job is None:
            raise NotFound("job not found")
        return Response(IngestJobSerializer(job).data)
