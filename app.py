"""VYON Fit Club Management System backend application."""

import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette import status

from config import settings
from routes import (
    admin_router,
    auth_router,
    dashboard_router,
    health_router,
    device_router,
    device_mgmt_router,
    mobile_auth_router,
    member_router,
    trainer_router,
    internal_router,
    public_router,
    website_enquiries_router,
    gym_tablet_router,
    broadcast_sso_router,
    gms_members_integration_router,
)


logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    settings.validate_jwt_configuration()

    app = FastAPI(
        title=settings.api_title,
        description=settings.api_description,
        version=settings.api_version,
        debug=settings.debug,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.get_cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(RequestValidationError)
    async def request_validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        logger.warning(
            "Request validation failed",
            extra={"path": str(request.url.path), "method": request.method},
            exc_info=exc,
        )
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": jsonable_encoder(exc.errors())},
        )

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(mobile_auth_router)
    app.include_router(dashboard_router)
    app.include_router(admin_router)
    app.include_router(member_router)
    app.include_router(trainer_router)
    app.include_router(device_router)
    app.include_router(device_mgmt_router)
    app.include_router(internal_router)
    app.include_router(public_router)
    app.include_router(website_enquiries_router)
    app.include_router(gym_tablet_router)
    app.include_router(broadcast_sso_router)
    app.include_router(gms_members_integration_router)
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=settings.debug)
