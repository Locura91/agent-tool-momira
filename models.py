"""
Database models.

SQLite for MVP. Swap DATABASE_URL to postgresql+asyncpg://... for production
— SQLAlchemy async works identically; only the driver changes.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import String, Text, DateTime, Boolean, ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Agent(Base):
    """One row per travel agency that has signed up."""

    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)

    # Agency identity — used to build the Brand passed to social_kit.render()
    agency_name: Mapped[str | None] = mapped_column(String(120))     # e.g. "Sunshine Travels"
    agency_url: Mapped[str | None] = mapped_column(String(2048))     # link in captions
    agency_site: Mapped[str | None] = mapped_column(String(253))     # domain shown on poster

    # Logo — stored as a base64 data URL in the DB (no external storage needed).
    # logo_r2_key kept as a nullable column so old rows don't break; unused now.
    logo_r2_key: Mapped[str | None] = mapped_column(String(512))     # legacy R2 key (unused)
    logo_url: Mapped[str | None] = mapped_column(Text)               # data: URL or public URL

    # Ribbon (drawn over the top-right corner of every poster)
    ribbon_text: Mapped[str | None] = mapped_column(String(40))      # free text: "Summer Sale 2026"
    ribbon_preset: Mapped[str | None] = mapped_column(String(20))    # NEW | SALE | BESTSELLER | HOT

    # Agency contact details (optional — shown on flyers if provided)
    agency_phone: Mapped[str | None] = mapped_column(String(40))
    agency_email: Mapped[str | None] = mapped_column(String(254))

    # Caption / poster language and currency
    # tc_lang: what TC is asked for ("EN" / "PL" / "DE" / "ES" etc.)
    # caption_lang: the language of the generated copy ("en" / "pl" / "de" / "es")
    # currency: what the poster quotes ("EUR" / "PLN" / "USD" / "GBP")
    tc_lang: Mapped[str | None] = mapped_column(String(5))            # default "EN"
    caption_lang: Mapped[str | None] = mapped_column(String(5))       # default "en"
    currency: Mapped[str | None] = mapped_column(String(5))           # default "EUR"

    # Review links (used in feedback emails)
    google_review_url: Mapped[str | None] = mapped_column(String(2048))    # agent's own Google review link
    tripadvisor_url: Mapped[str | None] = mapped_column(String(2048))      # agent's TripAdvisor link

    # TC Agency ID — links this account to a Travel Compositor agency
    tc_agency_id: Mapped[str | None] = mapped_column(String(80))

    # Role: "admin" can manage all agents; "agent" is a travel agency account
    role: Mapped[str] = mapped_column(String(10), default="agent", nullable=False)

    # Account state
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    def ribbon_label(self) -> str | None:
        """The text that actually appears on the poster (preset wins over free text)."""
        return self.ribbon_preset or self.ribbon_text or None


class Booking(Base):
    """One row per customer trip added manually by the agent."""

    __tablename__ = "bookings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    agent_id: Mapped[str] = mapped_column(String(36), ForeignKey("agents.id"), nullable=False, index=True)

    # Customer
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)

    # Trip
    package_id: Mapped[str | None] = mapped_column(String(120))
    package_title: Mapped[str | None] = mapped_column(String(500))
    return_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # TC booking reference (entered by the agent; used to auto-fill customer details)
    tc_booking_ref: Mapped[str | None] = mapped_column(String(80), index=True)

    # Feedback workflow
    # status: pending | sent
    feedback_status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    feedback_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Comma-separated platforms chosen at send time: "google,tripadvisor"
    feedback_platforms: Mapped[str | None] = mapped_column(String(100))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class Registration(Base):
    """One row per consumer registration submitted via a shareable package link."""

    __tablename__ = "registrations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    agent_id: Mapped[str] = mapped_column(String(36), ForeignKey("agents.id"), nullable=False, index=True)
    package_id: Mapped[str] = mapped_column(String(120), nullable=False)   # TC Holiday Package ID
    package_title: Mapped[str | None] = mapped_column(String(500))         # cached at submission time

    # Consumer details
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(40))
    nationality: Mapped[str | None] = mapped_column(String(100))

    # Extended fields added for full registration form
    street: Mapped[str | None] = mapped_column(String(255))              # street + house number
    postal_code: Mapped[str | None] = mapped_column(String(20))
    city: Mapped[str | None] = mapped_column(String(120))
    country_of_residence: Mapped[str | None] = mapped_column(String(100))
    passengers_json: Mapped[str | None] = mapped_column(Text)            # JSON: [{type,full_name,dob}]

    submitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class TravelDocument(Base):
    """A travel document (voucher, itinerary, confirmation) linked to a booking."""

    __tablename__ = "travel_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    agent_id: Mapped[str] = mapped_column(String(36), ForeignKey("agents.id"), nullable=False, index=True)

    # Link to booking — tc_booking_ref is the TC booking reference (e.g. "BNR-1021")
    tc_booking_ref: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    package_title: Mapped[str | None] = mapped_column(String(500))

    # Document metadata
    doc_type: Mapped[str] = mapped_column(String(40), nullable=False, default="voucher")  # voucher | itinerary | confirmation | other
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_size: Mapped[int | None] = mapped_column(nullable=True)  # bytes

    # Storage: R2 URL (preferred) or base64 data URI fallback
    r2_url: Mapped[str | None] = mapped_column(Text)
    file_data: Mapped[str | None] = mapped_column(Text)  # base64 data URI fallback

    # Customer name (for display)
    customer_name: Mapped[str | None] = mapped_column(String(200))

    # Travel dates (for sorting/display)
    departure_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    return_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class AgencyRegistration(Base):
    """Agency registration request submitted via the public form on agentur.momira.travel."""

    __tablename__ = "agency_registrations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))

    agency_name: Mapped[str] = mapped_column(String(200), nullable=False)
    street: Mapped[str] = mapped_column(String(255), nullable=False)
    postal_code: Mapped[str | None] = mapped_column(String(20))
    city: Mapped[str] = mapped_column(String(120), nullable=False)
    country: Mapped[str] = mapped_column(String(100), nullable=False)
    contact_person: Mapped[str] = mapped_column(String(200), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    whatsapp_number: Mapped[str | None] = mapped_column(String(40))
    tax_number: Mapped[str | None] = mapped_column(String(80))
    vat_id: Mapped[str | None] = mapped_column(String(40))
    billing_email: Mapped[str | None] = mapped_column(String(254))

    commercial_register_data: Mapped[str | None] = mapped_column(Text)
    logo_data: Mapped[str | None] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(30), default="PENDING_REVIEW", nullable=False)
    reject_reason: Mapped[str | None] = mapped_column(Text)
    tc_agency_id: Mapped[str | None] = mapped_column(String(80))
    agent_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("agents.id"))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
