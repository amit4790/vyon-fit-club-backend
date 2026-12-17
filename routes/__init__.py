"""
Routes Package
API route handlers
"""

from .health import router as health_router
from .auth import router as auth_router
from .dashboard import router as dashboard_router
from .admin import router as admin_router
from .device import router as device_router, mgmt_router as device_mgmt_router
from .mobile_auth import router as mobile_auth_router
from .member import router as member_router
from .trainer import router as trainer_router
from .internal import router as internal_router
from .public import router as public_router
from .website_enquiries import router as website_enquiries_router
from .gym_tablet import router as gym_tablet_router
from .broadcast_sso import router as broadcast_sso_router
from .gms_members_integration import router as gms_members_integration_router

__all__ = [
    "health_router",
    "auth_router",
    "dashboard_router",
    "admin_router",
    "device_router",
    "device_mgmt_router",
    "mobile_auth_router",
    "member_router",
    "trainer_router",
    "internal_router",
    "public_router",
    "website_enquiries_router",
    "gym_tablet_router",
    "broadcast_sso_router",
    "gms_members_integration_router",
]
