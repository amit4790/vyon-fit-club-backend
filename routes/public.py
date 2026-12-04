"""Unauthenticated public marketing endpoints."""

import logging

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from database import get_db
from models import WebsiteEnquiry
from schemas.public_google_reviews import PublicGoogleReviewsResponse
from schemas.public_membership_plans import (
    PublicMembershipPlanFamily,
    PublicMembershipPlanOption,
    PublicMembershipPlansResponse,
)
from services.google_places_reviews_service import GooglePlacesReviewsService
from schemas.website_enquiry import (
    WebsiteEnquiryCreateRequest,
    WebsiteEnquiryCreateResponse,
)
from services.subscription_service import SubscriptionService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/public", tags=["Public"])

_google_places_reviews_service = GooglePlacesReviewsService()


_GOOGLE_REVIEWS_NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
}


@router.get(
    "/google-reviews",
    response_model=PublicGoogleReviewsResponse,
    response_class=JSONResponse,
)
def get_public_google_reviews() -> JSONResponse:
    """
    Live Google Maps reviews via Places API (New).

    Fetched on each request — not cached or stored. Places returns at most five
    review entries (ordered by relevance, not full history).
    """
    payload = _google_places_reviews_service.fetch_public_reviews()
    return JSONResponse(
        content=payload.model_dump(),
        headers=_GOOGLE_REVIEWS_NO_STORE_HEADERS,
    )


@router.get("/membership-plans", response_model=PublicMembershipPlansResponse)
def get_public_membership_plans(db: Session = Depends(get_db)) -> PublicMembershipPlansResponse:
    """Anonymous read-only catalog of active membership plan prices for the marketing site."""
    catalog = SubscriptionService(db).get_plan_catalog()
    families = [
        PublicMembershipPlanFamily(
            family=family.family,
            description=family.description,
            includes=family.includes,
            options=[
                PublicMembershipPlanOption(
                    variant=option.variant,
                    duration_months=option.duration_months,
                    duration_label=option.duration_label,
                    base_price=option.base_price,
                    tax_percent=option.tax_percent,
                    tax_amount=option.tax_amount,
                    total_price=option.total_price,
                )
                for option in family.options
            ],
        )
        for family in catalog
    ]
    return PublicMembershipPlansResponse(message="Membership plans", data=families)


@router.post(
    "/enquiries",
    response_model=WebsiteEnquiryCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_website_enquiry(
    payload: WebsiteEnquiryCreateRequest,
    db: Session = Depends(get_db),
) -> WebsiteEnquiryCreateResponse:
    """Capture a membership or personal-training lead from the marketing site."""
    row = WebsiteEnquiry(
        full_name=payload.full_name.strip(),
        phone_number=payload.phone_number,
        email=(payload.email or "").strip() or None,
        intent=payload.intent.strip().lower(),
        plan_interest=(payload.plan_interest or "").strip() or None,
        status="new",
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    logger.info(
        "Website enquiry received",
        extra={
            "enquiry_id": row.id,
            "intent": row.intent,
            "plan_interest": row.plan_interest,
        },
    )

    return WebsiteEnquiryCreateResponse(
        message="Thank you. Our team will contact you shortly.",
        enquiry_id=row.id,
    )
