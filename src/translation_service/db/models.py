"""
The five tables of the service (plan section 8). No text of any request is stored: only tenants, service tokens, glossary entries
and request metadata.
"""
from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import ARRAY, CHAR, TIMESTAMP, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

GLOSSARY_STATUSES = ("draft", "ready", "sent", "accepted", "rejected")
GLOSSARY_APPLIED_STATUSES = ("ready", "sent", "accepted")      # the entries that act on output (draft and rejected never do)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(Text, primary_key=True)                       # slug, for example 'mitra'
    name: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[dt.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


class CallingService(Base):
    __tablename__ = "calling_services"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()"))
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    bearer_token_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False, unique=True)    # sha-256 hex of the svc_ token
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[dt.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


class CallingServiceTenant(Base):
    __tablename__ = "calling_service_tenants"
    service_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calling_services.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(Text, ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True)


class GlossaryEntry(Base):
    __tablename__ = "glossary_entries"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()"))
    tenant_id: Mapped[str] = mapped_column(Text, ForeignKey("tenants.id"), nullable=False)
    english_term: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str] = mapped_column(Text, nullable=False)                   # code from the Bhashini template list
    native_term: Mapped[str] = mapped_column(Text, nullable=False)
    also_ok: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default=text("'{}'"))
    wrong_english: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default=text("'{}'"))
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'draft'"))
    export_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[dt.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[dt.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    sent_at: Mapped[dt.datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        CheckConstraint("status IN ('draft','ready','sent','accepted','rejected')", name="ck_glossary_status"),
        Index("uq_glossary_entry", "tenant_id", "language", func.lower(english_term), "native_term", unique=True),
        Index("ix_glossary_tenant_status", "tenant_id", "status"),
    )


class RequestLog(Base):
    """Metadata of one API call. Never text."""
    __tablename__ = "request_log"
    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    caller_trace_id: Mapped[str | None] = mapped_column(Text)
    tenant_id: Mapped[str] = mapped_column(Text, nullable=False)
    service_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    endpoint: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    source_language: Mapped[str | None] = mapped_column(Text)
    target_language: Mapped[str | None] = mapped_column(Text)
    items: Mapped[int] = mapped_column(Integer, nullable=False)
    chars: Mapped[int] = mapped_column(Integer, nullable=False)
    failed_items: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    error_kind: Mapped[str | None] = mapped_column(Text)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("ix_request_log_tenant_created", "tenant_id", "created_at"),
        Index("ix_request_log_created", "created_at"),                   # the retention purge deletes by age alone
        Index("ix_request_log_trace", "caller_trace_id"),
    )
