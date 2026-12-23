"""Dialect-specific column types (PostgreSQL production vs SQLite test fixtures)."""

from __future__ import annotations

from sqlalchemy import BigInteger, Integer

# Production (PostgreSQL): BIGINT + IDENTITY per GMS migration r1s2t3u4v5w6.
# SQLite integration tests: INTEGER AUTOINCREMENT — BIGINT identity inserts can require explicit PK values.
BigIntIdentityPk = BigInteger().with_variant(Integer(), "sqlite")