"""Root URL configuration: health check + versioned /api/v1 endpoints."""

from django.urls import include, path

from api.views import HealthView

urlpatterns = [
    path("health", HealthView.as_view(), name="health"),
    path("api/v1/", include("api.urls")),
]

handler400 = "api.exceptions.bad_request_view"
handler404 = "api.exceptions.not_found_view"
handler500 = "api.exceptions.server_error_view"
