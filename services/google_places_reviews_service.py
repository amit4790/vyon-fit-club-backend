"""
Google Places API (New) — Place Details reviews for public marketing.

Policy (see Google Places API policies):
- Do not persist or cache review content server-side (HTTP responses use Cache-Control: no-store).
- Request only required fields; Places returns at most five review entries.
- Google may order displayed reviews by relevance; not a complete history.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from core.config import settings
from schemas.public_google_reviews import (
    PublicGoogleReviewItem,
    PublicGoogleReviewsResponse,
)

logger = logging.getLogger(__name__)

# Place Details (New): https://developers.google.com/maps/documentation/places/web-service/place-details
_PLACES_FIELD_MASK = "id,displayName,rating,userRatingCount,reviews"
_PLACES_BASE = "https://places.googleapis.com/v1/places/"


class GooglePlacesReviewsService:
    def is_configured(self) -> bool:
        return bool(
            settings.google_places_api_key.strip()
            and settings.google_places_place_id.strip()
        )

    def fetch_public_reviews(self) -> PublicGoogleReviewsResponse:
        if not self.is_configured():
            return PublicGoogleReviewsResponse(
                status="unconfigured",
                message=(
                    "Google Places integration is not configured. "
                    "Set GOOGLE_PLACES_API_KEY and GOOGLE_PLACES_PLACE_ID on the backend."
                ),
            )

        place_id = settings.google_places_place_id.strip()
        api_key = settings.google_places_api_key.strip()
        timeout = settings.google_places_request_timeout_seconds

        try:
            payload = self._request_place_details(place_id, api_key, timeout)
        except HTTPError as exc:
            logger.warning(
                "Google Places HTTP error",
                extra={
                    "status": exc.code,
                    "place_id": place_id,
                    "reason": exc.reason,
                },
            )
            return PublicGoogleReviewsResponse(
                status="unavailable",
                message="Google reviews are temporarily unavailable.",
            )
        except (URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            logger.warning(
                "Google Places request failed",
                extra={"place_id": place_id, "error_type": type(exc).__name__},
            )
            return PublicGoogleReviewsResponse(
                status="unavailable",
                message="Google reviews are temporarily unavailable.",
            )

        return self._map_place_details(payload)

    def _request_place_details(
        self, place_id: str, api_key: str, timeout: float
    ) -> dict[str, Any]:
        url = f"{_PLACES_BASE}{place_id}"
        request = Request(url, method="GET")
        request.add_header("X-Goog-Api-Key", api_key)
        request.add_header("X-Goog-FieldMask", _PLACES_FIELD_MASK)

        with urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body)

    def _map_place_details(self, payload: dict[str, Any]) -> PublicGoogleReviewsResponse:
        display = payload.get("displayName") or {}
        display_name = (display.get("text") or "").strip() or None

        rating = payload.get("rating")
        average_rating = float(rating) if rating is not None else None

        count_raw = payload.get("userRatingCount")
        total_rating_count = int(count_raw) if count_raw is not None else None

        reviews_raw = payload.get("reviews") or []
        reviews: list[PublicGoogleReviewItem] = []
        for entry in reviews_raw[:5]:
            item = self._map_review(entry)
            if item is not None:
                reviews.append(item)

        return PublicGoogleReviewsResponse(
            status="available",
            display_name=display_name,
            average_rating=average_rating,
            total_rating_count=total_rating_count,
            reviews=reviews,
        )

    def _map_review(self, entry: dict[str, Any]) -> PublicGoogleReviewItem | None:
        rating = entry.get("rating")
        if rating is None:
            return None

        text_obj = entry.get("text") or {}
        text = (text_obj.get("text") or "").strip()

        author = entry.get("authorAttribution") or {}
        author_name = (author.get("displayName") or "Google user").strip()

        return PublicGoogleReviewItem(
            rating=float(rating),
            text=text,
            author_display_name=author_name,
            author_photo_uri=author.get("photoUri"),
            author_profile_uri=author.get("uri"),
            relative_publish_time=entry.get("relativePublishTimeDescription"),
            google_maps_uri=entry.get("googleMapsUri"),
            flag_content_uri=entry.get("flagContentUri"),
        )