"""Public Google reviews endpoint — configuration, mapping, errors (no persistence)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import app
from core.config import settings
from services.google_places_reviews_service import GooglePlacesReviewsService

client = TestClient(app)


@pytest.fixture(autouse=True)
def _clear_google_places_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_places_api_key", "")
    monkeypatch.setattr(settings, "google_places_place_id", "")


def test_google_reviews_unconfigured() -> None:
    response = client.get("/api/public/google-reviews")
    assert response.status_code == 200
    cache_control = response.headers.get("cache-control", "")
    assert "no-store" in cache_control
    body = response.json()
    assert body["status"] == "unconfigured"
    assert body["reviews"] == []
    assert body["average_rating"] is None
    assert body["total_rating_count"] is None
    assert "google_places_api_key" not in body
    assert body.get("message", "").count("=") == 0  # no secret key material in payload


def test_google_reviews_response_no_store_header() -> None:
    response = client.get("/api/public/google-reviews")
    assert response.status_code == 200
    assert "no-store" in response.headers.get("cache-control", "").lower()
    assert response.headers.get("pragma") == "no-cache"


def test_google_reviews_maps_successful_place_details(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_places_api_key", "test-key")
    monkeypatch.setattr(settings, "google_places_place_id", "ChIJexample")

    google_payload = {
        "id": "places/ChIJexample",
        "displayName": {"text": "Vyon Fit Club"},
        "rating": 4.7,
        "userRatingCount": 42,
        "reviews": [
            {
                "rating": 5,
                "text": {"text": "Great gym."},
                "relativePublishTimeDescription": "2 weeks ago",
                "googleMapsUri": "https://maps.google.com/review/1",
                "flagContentUri": "https://maps.google.com/report/1",
                "authorAttribution": {
                    "displayName": "Alex",
                    "uri": "https://maps.google.com/user/1",
                    "photoUri": "https://lh3.googleusercontent.com/a/photo",
                },
            }
        ],
    }

    def _fake_request(place_id: str, api_key: str, timeout: float) -> dict:
        assert place_id == "ChIJexample"
        assert api_key == "test-key"
        return google_payload

    service = GooglePlacesReviewsService()
    with patch.object(service, "_request_place_details", side_effect=_fake_request):
        result = service.fetch_public_reviews()

    assert result.status == "available"
    assert result.display_name == "Vyon Fit Club"
    assert result.average_rating == 4.7
    assert result.total_rating_count == 42
    assert len(result.reviews) == 1
    review = result.reviews[0]
    assert review.rating == 5
    assert review.text == "Great gym."
    assert review.author_display_name == "Alex"
    assert review.google_maps_uri == "https://maps.google.com/review/1"


def test_google_reviews_endpoint_uses_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_places_api_key", "k")
    monkeypatch.setattr(settings, "google_places_place_id", "pid")

    from routes import public as public_routes

    fake = GooglePlacesReviewsService()

    def _fake_fetch():
        from schemas.public_google_reviews import PublicGoogleReviewsResponse

        return PublicGoogleReviewsResponse(
            status="available",
            average_rating=4.5,
            total_rating_count=10,
            reviews=[],
        )

    with patch.object(public_routes._google_places_reviews_service, "fetch_public_reviews", _fake_fetch):
        response = client.get("/api/public/google-reviews")

    assert response.status_code == 200
    assert response.json()["status"] == "available"
    assert response.json()["average_rating"] == 4.5


def test_google_reviews_http_error_returns_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_places_api_key", "k")
    monkeypatch.setattr(settings, "google_places_place_id", "pid")

    from urllib.error import HTTPError

    service = GooglePlacesReviewsService()

    def _raise_http(*_args, **_kwargs):
        raise HTTPError(url="https://places.googleapis.com", code=403, msg="Forbidden", hdrs=None, fp=None)

    with patch.object(service, "_request_place_details", side_effect=_raise_http):
        result = service.fetch_public_reviews()

    assert result.status == "unavailable"
    assert result.reviews == []


def test_google_reviews_timeout_returns_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_places_api_key", "k")
    monkeypatch.setattr(settings, "google_places_place_id", "pid")

    service = GooglePlacesReviewsService()

    with patch.object(service, "_request_place_details", side_effect=TimeoutError):
        result = service.fetch_public_reviews()

    assert result.status == "unavailable"


def test_google_reviews_logs_without_api_key(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "google_places_api_key", "secret-api-key-value")
    monkeypatch.setattr(settings, "google_places_place_id", "pid")

    from urllib.error import HTTPError

    service = GooglePlacesReviewsService()

    def _raise_http(*_args, **_kwargs):
        raise HTTPError(url="https://places.googleapis.com", code=500, msg="Error", hdrs=None, fp=None)

    with caplog.at_level("WARNING"):
        with patch.object(service, "_request_place_details", side_effect=_raise_http):
            service.fetch_public_reviews()

    combined = " ".join(caplog.messages)
    assert "secret-api-key-value" not in combined
    assert json.dumps({"google_places_api_key": "secret"}) not in combined