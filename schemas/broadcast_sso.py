"""Broadcast SSO handoff schemas (GMS response contract)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class BroadcastSsoHandoffResponse(BaseModel):
    success: bool = Field(True, description="Whether the handoff was issued")
    code: str = Field(..., min_length=16, max_length=256)
    expires_in: int = Field(..., ge=1, le=300)
    callback_url: str = Field(..., description="Broadcast OAuth-style callback base URL")