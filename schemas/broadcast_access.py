"""Broadcast launch eligibility for Vyon admin navigation."""

from __future__ import annotations

from pydantic import BaseModel, Field


class BroadcastAccessResponse(BaseModel):
    success: bool = Field(True, description="Whether access metadata was resolved")
    organization_entitled: bool = Field(
        description="Organisation purchased WhatsApp Broadcast on GMS",
    )
    user_can_launch: bool = Field(
        description="Current user may open Broadcast via SSO handoff",
    )