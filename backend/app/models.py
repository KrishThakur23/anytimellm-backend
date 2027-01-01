import uuid
from datetime import date, datetime
from typing import List, Optional
from sqlalchemy import String, Text, Numeric, Boolean, ForeignKey, DateTime, JSON, Date, Integer, LargeBinary, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.database import Base

class Business(Base):
    __tablename__ = "businesses"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    api_settings: Mapped[dict] = mapped_column(JSON, default=dict, server_default='{}')
    business_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    onboarding_status: Mapped[str] = mapped_column(String(50), default="pending", server_default="'pending'")
    timezone: Mapped[Optional[str]] = mapped_column(String(64), nullable=True) # IANA name, e.g. 'Asia/Kolkata'
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    documents: Mapped[List["Document"]] = relationship(back_populates="business", cascade="all, delete-orphan")
    catalogs: Mapped[List["Catalog"]] = relationship(back_populates="business", cascade="all, delete-orphan")
    customers: Mapped[List["Customer"]] = relationship(back_populates="business", cascade="all, delete-orphan")
    conversations: Mapped[List["Conversation"]] = relationship(back_populates="business", cascade="all, delete-orphan")
    orders: Mapped[List["Order"]] = relationship(back_populates="business", cascade="all, delete-orphan")
    users: Mapped[List["User"]] = relationship(back_populates="business", cascade="all, delete-orphan")
    subscription: Mapped["Subscription"] = relationship(back_populates="business", uselist=False, cascade="all, delete-orphan")


class Document(Base):
    __tablename__ = "documents"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    file_name: Mapped[str] = mapped_column(String(255), nullable=False)
    file_type: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="pending") # 'pending', 'processing', 'completed', 'failed'
    raw_content: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    file_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True) # None when there is no file to send: web pages and old uploads
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False, server_default='false') # the assistant may send the file to customers
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    business: Mapped["Business"] = relationship(back_populates="documents")
    file: Mapped[Optional["DocumentFile"]] = relationship(uselist=False, cascade="all, delete-orphan")


class DocumentFile(Base):
    """The uploaded file itself, kept apart so that listing documents doesn't load it."""
    __tablename__ = "document_files"
    
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)


class Catalog(Base):
    __tablename__ = "catalogs"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    category: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    price: Mapped[Optional[float]] = mapped_column(Numeric(10, 2), nullable=True)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict, server_default='{}')
    is_available: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    business: Mapped["Business"] = relationship(back_populates="catalogs")


class Customer(Base):
    __tablename__ = "customers"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    phone_number: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, index=True) # digits with country code, or any name typed in web chat
    name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    metadata_: Mapped[dict] = mapped_column(JSON, default=dict, server_default='{}')
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    business: Mapped["Business"] = relationship(back_populates="customers")
    conversations: Mapped[List["Conversation"]] = relationship(back_populates="customer", cascade="all, delete-orphan")
    orders: Mapped[List["Order"]] = relationship(back_populates="customer", cascade="all, delete-orphan")


class Conversation(Base):
    __tablename__ = "conversations"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    channel: Mapped[str] = mapped_column(String(50), nullable=False) # 'whatsapp' or 'web'
    status: Mapped[str] = mapped_column(String(50), default="active") # 'active' or 'closed'
    is_ai_paused: Mapped[bool] = mapped_column(Boolean, default=False, server_default='false')
    pending_action: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    ai_pause_reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    ai_paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    business: Mapped["Business"] = relationship(back_populates="conversations")
    customer: Mapped["Customer"] = relationship(back_populates="conversations")
    messages: Mapped[List["Message"]] = relationship(back_populates="conversation", cascade="all, delete-orphan")


class Message(Base):
    __tablename__ = "messages"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    sender: Mapped[str] = mapped_column(String(50), nullable=False) # 'customer' or 'agent'
    content: Mapped[str] = mapped_column(Text, nullable=False)
    delivery_failed: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # '<business id>:<WhatsApp message id>'. The column keeps its old name so existing databases need no migration.
    external_message_id: Mapped[Optional[str]] = mapped_column("meta_message_id", String(255), unique=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class Order(Base):
    __tablename__ = "orders"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict, server_default='{}')
    status: Mapped[str] = mapped_column(String(50), default="pending") # 'pending', 'confirmed', 'cancelled'
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    business: Mapped["Business"] = relationship(back_populates="orders")
    customer: Mapped["Customer"] = relationship(back_populates="orders")
    booking: Mapped[Optional["Booking"]] = relationship(back_populates="order", uselist=False, cascade="all, delete-orphan")


# --- Calendar ---
# Calendar times are the business's own clock time, stored without a zone.

class CalendarSettings(Base):
    __tablename__ = "calendar_settings"
    
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), primary_key=True)
    hours: Mapped[dict] = mapped_column(JSON, default=dict) # {"mon": [["10:00", "20:00"]]}. A missing day is closed.
    closed_dates: Mapped[list] = mapped_column(JSON, default=list) # ["2026-12-25"]
    appointment_minutes: Mapped[int] = mapped_column(Integer, default=30) # for services without their own length
    feed_url: Mapped[Optional[str]] = mapped_column(Text, nullable=True) # iCal link to copy classes from. Anyone who has it can read that calendar.
    feed_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    feed_synced_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    feed_error: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    default_places: Mapped[Optional[int]] = mapped_column(Integer, nullable=True) # places in a class. None means customers can't book them.
    class_places: Mapped[dict] = mapped_column(JSON, default=dict) # {"Spin": 12}, for classes that differ from the default


class Bookable(Base):
    """A person, table or room that customers can book."""
    __tablename__ = "bookables"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    details: Mapped[Optional[str]] = mapped_column(String(255), nullable=True) # e.g. 'Senior stylist' or 'Window table, seats 2'
    hours: Mapped[Optional[dict]] = mapped_column(JSON(none_as_null=True), nullable=True) # None means the business's hours
    is_active: Mapped[bool] = mapped_column(Boolean, default=True) # False once removed, so that its bookings stay
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class ClassSession(Base):
    """One class or event, copied from the business's linked calendar."""
    __tablename__ = "class_sessions"
    __table_args__ = (UniqueConstraint("business_id", "source_key"),)
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False) # stays the same when the class is moved or renamed
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    location: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    is_removed: Mapped[bool] = mapped_column(Boolean, default=False) # gone from the linked calendar, but people had booked it


class Booking(Base):
    """Time taken in the calendar, by a customer's order or, without an order, by the owner."""
    __tablename__ = "bookings"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), nullable=True, unique=True)
    # One of these two is set: a person, table or room, or a place in a class.
    bookable_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("bookables.id", ondelete="CASCADE"), nullable=True, index=True)
    class_session_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("class_sessions.id", ondelete="CASCADE"), nullable=True, index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True) # for a class, the time the customer was told
    ends_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    people: Mapped[int] = mapped_column(Integer, default=1)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    order: Mapped[Optional["Order"]] = relationship(back_populates="booking")
    bookable: Mapped[Optional["Bookable"]] = relationship()
    class_session: Mapped[Optional["ClassSession"]] = relationship()


# --- Leads ---

class LeadContact(Base):
    """Someone on the business's team who is told about leads worth at least `min_value`."""
    __tablename__ = "lead_contacts"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    phone: Mapped[str] = mapped_column(String(50), nullable=False) # digits with country code, as in Customer.phone_number
    min_value: Mapped[float] = mapped_column(Numeric(12, 2), default=0)


class Lead(Base):
    __tablename__ = "leads"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    interest: Mapped[str] = mapped_column(Text, nullable=False)
    value: Mapped[Optional[float]] = mapped_column(Numeric(12, 2), nullable=True)
    status: Mapped[str] = mapped_column(String(50), default="new")
    auto_follow_up: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    follow_up_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Copied from the contact, so that the record stays true when contacts change.
    assigned_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    assigned_phone: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    alerted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    alert_error: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    alert_attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_alert_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True, index=True) # None when there is nothing to send
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    customer: Mapped["Customer"] = relationship()


class User(Base):
    __tablename__ = "users"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(50), default="owner", server_default="'owner'") # 'owner', 'admin', 'member'
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    
    business: Mapped["Business"] = relationship(back_populates="users")


# --- Billing & Subscription Models ---

class WhatsAppTrial(Base):
    __tablename__ = "whatsapp_trials"
    # Retain eligibility history even if the workspace or connection is removed.
    number_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    business_id: Mapped[uuid.UUID] = mapped_column(unique=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CycleCustomer(Base):
    __tablename__ = "cycle_customers"
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), primary_key=True)
    cycle_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)


class Subscription(Base):
    __tablename__ = "subscriptions"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, unique=True)
    plan_type: Mapped[str] = mapped_column(String(50), default="STARTER") # STARTER, GROWTH, ENTERPRISE
    status: Mapped[str] = mapped_column(String(50), default="pending_payment") # trialing, active, pending_payment, past_due, canceled, expired, suspended
    subscription_status_reason: Mapped[Optional[str]] = mapped_column(String(100), nullable=True) # expired_trial, payment_failed, etc.
    payment_failed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    subscription_start_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    subscription_end_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow, onupdate=datetime.utcnow)
    
    business: Mapped["Business"] = relationship(back_populates="subscription")


class PayUOrder(Base):
    __tablename__ = "payu_orders"
    txnid: Mapped[str] = mapped_column(String(20), primary_key=True)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id"), index=True)
    # Only one outstanding transaction per workspace. Released on terminal status.
    open_business: Mapped[Optional[uuid.UUID]] = mapped_column(unique=True)
    environment: Mapped[str] = mapped_column(String(8))
    plan: Mapped[str] = mapped_column(String(16))
    months: Mapped[int] = mapped_column(Integer)
    amount_paise: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    payment_id: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    next_check: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True)


class SubscriptionHistory(Base):
    __tablename__ = "subscription_history"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    old_plan: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    new_plan: Mapped[str] = mapped_column(String(50), nullable=False)
    status_change: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    amount: Mapped[Optional[float]] = mapped_column(Numeric(10, 2), nullable=True)
    provider: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class PlanEntitlement(Base):
    __tablename__ = "plan_entitlements"
    
    plan_type: Mapped[str] = mapped_column(String(50), primary_key=True)
    max_documents: Mapped[int] = mapped_column(Integer, default=0)
    max_conversations: Mapped[int] = mapped_column(Integer, default=0) # per month or billing period
    max_agents: Mapped[int] = mapped_column(Integer, default=1)
    max_products: Mapped[int] = mapped_column(Integer, default=0)
    max_integrations: Mapped[int] = mapped_column(Integer, default=0)
    max_users: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow, onupdate=datetime.utcnow)


class ConversionEvent(Base):
    __tablename__ = "conversion_events"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False) # Trial Started, Knowledge Uploaded, etc.
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class UsageSnapshot(Base):
    __tablename__ = "usage_snapshots"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), nullable=False, index=True)
    date: Mapped[datetime] = mapped_column(Date, nullable=False, index=True)
    conversation_count: Mapped[int] = mapped_column(Integer, default=0)
    document_count: Mapped[int] = mapped_column(Integer, default=0)
    order_count: Mapped[int] = mapped_column(Integer, default=0)
    revenue_assisted: Mapped[float] = mapped_column(Numeric(10, 2), default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class BillingWebhookEvent(Base):
    __tablename__ = "billing_webhook_events"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    provider: Mapped[str] = mapped_column(String(50), nullable=False) # e.g., payu
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(50), default="pending") # pending, processed, failed
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("businesses.id", ondelete="SET NULL"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(255), nullable=False)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class RevokedToken(Base):
    __tablename__ = "revoked_tokens"

    jti: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class MetaConnection(Base):
    __tablename__ = "meta_connections"
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), primary_key=True)
    waba: Mapped[str] = mapped_column(String(32), unique=True)
    phone_id: Mapped[str] = mapped_column(String(32), unique=True)
    phone: Mapped[str] = mapped_column(String(16), unique=True)
    name: Mapped[Optional[str]] = mapped_column(String(255))
    encrypted_token: Mapped[str] = mapped_column(Text)
    busy_until: Mapped[Optional[datetime]] = mapped_column(DateTime)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[Optional[str]] = mapped_column(String(32))
    generation: Mapped[uuid.UUID] = mapped_column(default=uuid.uuid4, unique=True)


class MetaInbox(Base):
    __tablename__ = "meta_inbox"
    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    outgoing: Mapped[bool] = mapped_column(Boolean)
    generation: Mapped[uuid.UUID] = mapped_column(ForeignKey("meta_connections.generation", ondelete="CASCADE"), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(default=datetime.utcnow)
    available_at: Mapped[datetime] = mapped_column(default=datetime.utcnow, index=True)
    attempts: Mapped[int] = mapped_column(default=0)


class PromotionConsent(Base):
    __tablename__ = "promotion_consents"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    phone: Mapped[str] = mapped_column(String(16), index=True)
    allowed: Mapped[bool]
    source: Mapped[str] = mapped_column(String(255))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    message: Mapped[str] = mapped_column(Text)
    segment: Mapped[str] = mapped_column(String(32))
    interest: Mapped[str] = mapped_column(String(100))
    automatic: Mapped[bool]
    enabled: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=datetime.utcnow)


class OrderAlert(Base):
    """Created atomically with a customer-confirmed order request."""
    __tablename__ = "order_alerts"
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    due: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), index=True, nullable=True)
    stage: Mapped[int] = mapped_column(default=0)
    attempts: Mapped[int] = mapped_column(default=0)


class AlertDevice(Base):
    __tablename__ = "alert_devices"
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    business_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("businesses.id", ondelete="CASCADE"))
    subscription: Mapped[bytes] = mapped_column(LargeBinary)
