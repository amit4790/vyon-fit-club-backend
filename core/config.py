"""
Application Configuration
Centralized configuration management for the VYON Backend.
"""

import secrets
from typing import List

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Application Info
    environment: str = "development"
    debug: bool = True
    api_title: str = "VYON Fit Club Management API"
    api_version: str = "0.1.0"
    api_description: str = "Backend API for VYON Fit Club Management System"

    # CORS Settings
    cors_origins: str = "http://localhost:5173,http://localhost:3000"

    # Database Settings
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/vyonfitclub"
    # Optional read-only prod URL for scripts (not used by the API runtime).
    database_url_prod: str = ""
    # Pytest/integration Postgres (`TEST_DATABASE_URL`). Loaded for Settings validation only —
    # application runtime and `database.session` use `database_url` exclusively.
    test_database_url: str = ""
    # Disposable Postgres for migration roundtrip tests (`MIGRATION_TEST_DATABASE_URL`).
    migration_test_database_url: str = ""

    # ZKTeco device settings (legacy pyzk/Standalone SDK)
    zkteco_device_host: str = "192.168.31.218"
    zkteco_device_port: int = 4370
    zkteco_device_id: int = 1
    zkteco_communication_key: int = 0
    zkteco_timeout_seconds: int = 10
    zkteco_force_udp: bool = False
    zkteco_map_6001_to_unauth: bool = True
    zkteco_omit_ping: bool = True
    zkteco_encoding: str = "UTF-8"

    # ZKTeco PUSH Protocol settings (official iClock/ADMS HTTP protocol)
    device_push_enabled: bool = True
    # Full raw payload logging (Render logs / extras). Keep false in production.
    device_push_log_raw: bool = False
    # Device ATTLOG timestamps are local wall clock with no offset (gym is India).
    device_timezone: str = "Asia/Kolkata"
    # Throttle push_devices.last_seen writes (seconds) for heartbeats and getrequest.
    # POST cdata/devicecmd still force-touch so real uploads keep Neon warm enough
    # for ZKTeco's short upload timeouts.
    device_presence_write_interval_seconds: int = 120
    # After an empty getrequest poll, skip Neon for this many seconds (process-local).
    # Keep short on multi-instance Render: queueing on one instance does not clear
    # another instance's window until it expires (worst-case command delay ≈ this value).
    # queue_command() calls mark_command_queued so the same process delivers immediately.
    device_empty_poll_skip_seconds: int = 300
    # Comma-separated push_devices.serial_number values to skip when queueing sync
    # commands (e.g. lab placeholders TEST, TESTPROBE). Real gym device still syncs.
    device_push_exclude_serials: str = ""
    # Non-destructive membership expiry: move users between access groups (not Pri=1 / DELETE).
    device_access_group_active: int = 1
    device_access_group_denied: int = 2
    device_userinfo_verify: int = -1
    device_userinfo_tz: str = "0000000100000000"
    # Pilot-only manual queue via scripts/dry_run_grp_access_command.py --queue
    device_access_grp_pilot_pin: str = "242"
    device_access_grp_pilot_serial: str = "TBS2254700504"
    # Only these cdata tables are written to device_attendance_logs (comma-separated).
    # OPERLOG/BIODATA are ack'd without insert. Set "ATTLOG,USERINFO" while debugging sync.
    device_persist_cdata_tables: str = "ATTLOG"
    # Retention: punches for admin export window; raw blobs are debug-only.
    attendance_punch_retention_days: int = 90
    # Calendar months of punch data to keep (current month + prior months - 1).
    # Purge is intended monthly (e.g. cron on the 1st), not daily.
    attendance_punch_retention_months: int = 3
    device_raw_log_retention_days: int = 14
    # Shared secret for POST /api/internal/cron/* (Render Cron Job header X-Cron-Secret).
    # Daily: sync-expired-memberships. Monthly: purge-attendance.
    cron_secret: str = ""

    # Google Places API (New) — public marketing reviews (server-side only; never expose key)
    google_places_api_key: str = ""
    google_places_place_id: str = ""
    google_places_request_timeout_seconds: float = 10.0

    # Production administrator bootstrap settings
    super_admin_email: str = "admin@vyonfitclub.com"
    super_admin_name: str = "VYON Administrator"
    super_admin_password: str = ""

    # JWT settings
    jwt_secret_key: str = ""
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440

    # GMS trusted Vyon → Broadcast SSO (server-side only; never expose to browsers).
    gms_vyon_broadcast_sso_url: str = ""
    gms_vyon_broadcast_sso_integration_secret: str = ""
    gms_vyon_broadcast_sso_request_timeout_seconds: float = 15.0
    gms_vyon_broadcast_sso_request_skew_seconds: int = 90
    gms_members_integration_organization_slug: str = "vyon"
    # AsyncBiz platform organisation UUID for deferred invoice WhatsApp intents (W2). Optional until enabled.
    gms_vyon_organization_id: str = ""

    # Mobile OTP / PIN auth
    mobile_otp_ttl_seconds: int = 300
    mobile_otp_session_ttl_minutes: int = 10
    mobile_otp_max_verify_attempts: int = 5
    mobile_pin_min_length: int = 4
    mobile_pin_max_length: int = 6
    mobile_pin_max_failed_attempts: int = 5
    mobile_pin_lockout_minutes: int = 15

    _generated_jwt_secret: str | None = None

    class Config:
        env_file = ".env"
        case_sensitive = False

    @property
    def environment_name(self) -> str:
        return self.environment.strip().lower()

    @property
    def is_local_environment(self) -> bool:
        return self.environment_name in {"development", "dev", "local", "test"}

    @property
    def is_production_like_environment(self) -> bool:
        return self.environment_name in {"production", "prod", "staging", "stage"}

    @property
    def get_cors_origins(self) -> List[str]:
        """Parse CORS origins from comma-separated string."""
        return [origin.strip() for origin in self.cors_origins.split(",")]

    @property
    def device_persist_cdata_table_set(self) -> set[str]:
        """Uppercase table names allowed to persist into device_attendance_logs."""
        return {
            part.strip().upper()
            for part in self.device_persist_cdata_tables.split(",")
            if part.strip()
        }

    @property
    def device_push_exclude_serial_set(self) -> set[str]:
        """Serial numbers excluded from member/trainer device command queueing."""
        return {
            part.strip()
            for part in self.device_push_exclude_serials.split(",")
            if part.strip()
        }

    @property
    def effective_jwt_secret_key(self) -> str:
        """Resolve JWT secret, allowing a temporary local-only fallback.

        Development/local/test can auto-generate a process-local random secret so
        contributors can run the app without secret provisioning.
        """
        if self.jwt_secret_key.strip():
            return self.jwt_secret_key.strip()

        if self.is_local_environment:
            if self._generated_jwt_secret is None:
                self._generated_jwt_secret = secrets.token_urlsafe(64)
            return self._generated_jwt_secret

        raise ValueError("JWT_SECRET_KEY is required when environment is not local development")

    def validate_jwt_configuration(self) -> None:
        """Validate JWT settings at startup for fail-fast production safety.

        Production-like environments must always provide JWT_SECRET_KEY through
        environment configuration. Local environments may rely on fallback.
        """
        if self.jwt_algorithm.strip().upper() != "HS256":
            raise ValueError("JWT_ALGORITHM must be HS256")

        if self.access_token_expire_minutes <= 0:
            raise ValueError("ACCESS_TOKEN_EXPIRE_MINUTES must be greater than zero")

        if self.zkteco_device_port <= 0:
            raise ValueError("ZKTECO_DEVICE_PORT must be greater than zero")

        if self.zkteco_timeout_seconds <= 0:
            raise ValueError("ZKTECO_TIMEOUT_SECONDS must be greater than zero")

        if self.zkteco_device_id <= 0:
            raise ValueError("ZKTECO_DEVICE_ID must be greater than zero")

        if self.is_production_like_environment and not self.jwt_secret_key.strip():
            raise ValueError("JWT_SECRET_KEY is required in production-like environments")

        # Resolve secret once during startup to surface config errors early.
        _ = self.effective_jwt_secret_key


# Global settings instance
settings = Settings()
