"""Versioned API routes (mounted under /api/v1/)."""

from django.urls import path

from api import views

urlpatterns = [
    path("health", views.HealthView.as_view(), name="api-health"),
    path("search", views.SearchView.as_view(), name="search"),
    path("shops/nearby", views.NearbyShopsView.as_view(), name="shops-nearby"),
    path("shops", views.RegisterShopView.as_view(), name="shops"),
    path("basket/optimize", views.OptimizeBasketView.as_view(), name="basket-optimize"),
    path("prices/manual", views.ManualPricesView.as_view(), name="prices-manual"),
    path("ingest/voice", views.IngestVoiceView.as_view(), name="ingest-voice"),
    path("ingest/image", views.IngestImageView.as_view(), name="ingest-image"),
    path("ingest/jobs/<str:job_id>", views.IngestJobView.as_view(), name="ingest-job"),
    path(
        "ingest/jobs/<str:job_id>/confirm",
        views.ConfirmIngestJobView.as_view(),
        name="ingest-job-confirm",
    ),
]
