"""Public Google Places review payload (transient; not stored)."""

from typing import Literal

from pydantic import BaseModel, Field

GoogleReviewsStatus = Literal["available", "unconfigured", "unavailable"]


class PublicGoogleReviewItem(BaseModel):
    rating: float = Field(..., ge=0, le=5)
    text: str = ""
    author_display_name: str = ""
    author_photo_uri: str | None = None
    author_profile_uri: str | None = None
    relative_publish_time: str | None = None
    google_maps_uri: str | None = None
    flag_content_uri: str | None = None


class PublicGoogleReviewsResponse(BaseModel):
    """Stable contract for marketing site. No API keys or raw Google payloads."""

    status: GoogleReviewsStatus
    message: str | None = None
    display_name: str | None = None
    average_rating: float | None = None
    total_rating_count: int | None = None
    reviews: list[PublicGoogleReviewItem] = Field(default_factory=list)