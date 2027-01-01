"""Tenant-scoped customer directory and review-only marketing audiences."""
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.database import request_db
from app.models import Campaign, Customer, Lead, LeadContact, Order, PromotionConsent, User
from app.services.security import get_current_user
from app.services.whatsapp import whatsapp_contact

router = APIRouter(prefix="/api/customers", tags=["Customers"])
Segment = Literal["all", "open", "lost", "buyers", "repeat", "recovery", "inactive"]


class Draft(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=1024)
    interest: str = Field(default="", max_length=100)
    segment: Segment
    automatic: bool = False
    enabled: bool = True


def consent_column(field, bid):
    return (select(field).where(PromotionConsent.business_id == bid,
                                PromotionConsent.phone == Customer.phone_number)
            .order_by(PromotionConsent.recorded_at.desc(), PromotionConsent.allowed.asc(),
                      PromotionConsent.id.desc()).limit(1).correlate(Customer).scalar_subquery())


def directory(db, bid, segment="all", interest=""):
    orders = db.query(Order.customer_id, func.count().label("sales"),
                      func.max(Order.created_at).label("last_sale")).filter_by(
        business_id=bid).filter(Order.status.in_(("confirmed", "preparing", "ready", "completed"))).group_by(Order.customer_id).subquery()
    leads = db.query(Lead.customer_id).filter_by(business_id=bid)
    if interest:
        leads = leads.filter(func.lower(Lead.interest).contains(interest.lower(), autoescape=True))
    if segment in ("open", "recovery"):
        leads = leads.filter(Lead.status.in_(["new", "contacted"]))
    if segment == "lost":
        leads = leads.filter(Lead.status == "lost")
    if segment == "recovery":
        leads = leads.filter(Lead.created_at <= datetime.now(timezone.utc) - timedelta(days=3))
    query = db.query(Customer, func.coalesce(orders.c.sales, 0),
                     consent_column(PromotionConsent.allowed, bid)).outerjoin(
        orders, orders.c.customer_id == Customer.id).filter(Customer.business_id == bid)
    if interest or segment in ("open", "lost", "recovery"):
        query = query.filter(Customer.id.in_(leads))
    if segment in ("lost", "recovery"):
        query = query.filter(orders.c.sales.is_(None))
    if segment in ("buyers", "repeat", "inactive"):
        query = query.filter(orders.c.sales >= (2 if segment == "repeat" else 1))
    if segment == "inactive":
        query = query.filter(orders.c.last_sale <= datetime.now(timezone.utc) - timedelta(days=60))
    return query


def subscribed(query, bid):
    return query.filter(consent_column(PromotionConsent.allowed, bid).is_(True),
                        ~Customer.phone_number.in_(select(LeadContact.phone).where(LeadContact.business_id == bid)))


@router.get("")
def customers(page: int = Query(1, ge=1), q: str = Query("", max_length=100),
              segment: Segment = "all", opted: bool = False,
              user: User = Depends(get_current_user), db: Session = request_db):
    bid = user.business_id
    query = directory(db, bid, segment)
    if opted:
        query = subscribed(query, bid)
    if q.strip():
        query = query.filter(or_(func.lower(Customer.name).contains(q.strip().lower(), autoescape=True),
                                 Customer.phone_number.contains(q.strip(), autoescape=True)))
    rows = query.add_columns(consent_column(PromotionConsent.recorded_at, bid),
                             consent_column(PromotionConsent.source, bid)).order_by(
        Customer.created_at.desc(), Customer.id).offset((page-1)*20).limit(20).all()
    latest = {}
    for lead in db.query(Lead).filter(Lead.business_id == bid, Lead.customer_id.in_(
            [row[0].id for row in rows])).order_by(Lead.created_at.desc()):
        latest.setdefault(lead.customer_id, lead)
    items = []
    for customer, sales, allowed, recorded, source in rows:
        lead = latest.get(customer.id)
        items.append(dict(id=customer.id, name=customer.name, phone=customer.phone_number,
                          orders=sales, allowed=allowed, recorded=recorded, source=source,
                          interest=lead.interest if lead else None, stage=lead.status if lead else None))
    return dict(items=items, total=query.count(), manage=user.role in ("owner", "admin"))


@router.get("/overview")
def overview(user: User = Depends(get_current_user), db: Session = request_db):
    bid = user.business_id
    people = directory(db, bid)
    return dict(total=people.count(), buyers=directory(db, bid, "buyers").count(),
                subscribers=subscribed(people, bid).with_entities(Customer.phone_number).distinct().count(),
                open=db.query(Lead).filter(Lead.business_id == bid, Lead.status.in_(["new", "contacted"])).count())


def manager(user: User = Depends(get_current_user)):
    if user.role not in ("admin", "owner"):
        raise HTTPException(403, "Only owners and admins can manage promotions.")
    return user


@router.post("/{customer_id}/unsubscribe")
def unsubscribe(customer_id: UUID, user: User = Depends(manager), db: Session = request_db):
    customer = db.query(Customer).filter_by(id=customer_id, business_id=user.business_id).first()
    if not customer or not whatsapp_contact(customer.phone_number):
        raise HTTPException(404, "WhatsApp customer not found.")
    db.add(PromotionConsent(business_id=user.business_id, phone=whatsapp_contact(customer.phone_number),
                            allowed=False, source="Removed by team", recorded_at=datetime.now(timezone.utc)))
    db.commit()
    return {"allowed": False}


@router.get("/audience")
def audience(segment: Segment, interest: str = Query("", max_length=100),
             user: User = Depends(manager), db: Session = request_db):
    bid = user.business_id
    matches = directory(db, bid, segment, interest.strip())
    phones = subscribed(matches, bid).with_entities(Customer.phone_number).distinct()
    return dict(matched=matches.count(), eligible=phones.count(),
                sample=[p for p, in phones.order_by(Customer.phone_number).limit(5)])


@router.get("/campaigns")
def campaigns(user: User = Depends(manager), db: Session = request_db):
    return db.query(Campaign).filter_by(business_id=user.business_id).order_by(Campaign.created_at.desc()).all()


@router.post("/campaigns")
def create(payload: Draft, user: User = Depends(manager), db: Session = request_db):
    row = Campaign(business_id=user.business_id, **payload.model_dump())
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def owned(db, user, key):
    row = db.query(Campaign).filter_by(id=key, business_id=user.business_id).first()
    if not row:
        raise HTTPException(404, "Campaign not found.")
    return row


@router.put("/campaigns/{key}")
def update(key: UUID, payload: Draft, user: User = Depends(manager), db: Session = request_db):
    row = owned(db, user, key)
    for name, value in payload.model_dump().items():
        setattr(row, name, value)
    db.commit()
    db.refresh(row)
    return row


@router.delete("/campaigns/{key}")
def remove(key: UUID, user: User = Depends(manager), db: Session = request_db):
    db.delete(owned(db, user, key))
    db.commit()
    return {"deleted": True}


@router.get("/opportunities")
def opportunities(user: User = Depends(get_current_user), db: Session = request_db):
    """Use the same due dates and eligibility rules as the destination views."""
    from app.models import Business, Conversation, Message
    from app.services.calendar import local_now

    bid = user.business_id
    today = local_now(db.get(Business, bid)).date()
    leads = db.query(Lead).filter_by(business_id=bid)
    due = leads.filter(Lead.status.in_(("new", "contacted")), Lead.follow_up_on <= today)
    count, valued, amount = due.with_entities(
        func.count(), func.count(Lead.value), func.sum(Lead.value)).one()
    # One observation per customer, starting at their first enquiry in the period.
    cohort = leads.filter(Lead.created_at >= datetime.now(timezone.utc) - timedelta(days=30)).with_entities(
        Lead.customer_id.label("customer"), func.min(Lead.created_at).label("since")
    ).group_by(Lead.customer_id).subquery()
    returned = db.query(Message.id).join(Conversation).filter(
        Conversation.business_id == bid, Conversation.customer_id == cohort.c.customer,
        Conversation.channel == "whatsapp", Message.sender == "customer",
        Message.created_at > cohort.c.since,
        ~func.lower(func.trim(Message.content)).in_(["join offers", "stop", "unsubscribe", "stop offers", "opt out"])
    ).exists()
    bought = db.query(Order.id).filter(
        Order.business_id == bid, Order.customer_id == cohort.c.customer,
        Order.created_at > cohort.c.since,
        Order.status.in_(("confirmed", "preparing", "ready", "completed"))
    ).exists()
    from sqlalchemy import case
    people, replies, buyers = db.query(func.count(), func.count(case((returned, 1))),
                                      func.count(case((bought, 1)))).select_from(cohort).one()
    groups = {}
    if user.role in ("owner", "admin"):
        for segment in ("recovery", "inactive"):
            matches = directory(db, bid, segment)
            numbers = subscribed(matches, bid).with_entities(Customer.phone_number).distinct()
            groups[segment] = dict(matched=matches.count(), eligible=numbers.count())
    return dict(due=count, valued=valued, amount=float(amount or 0), groups=groups,
                people=people, replies=replies, buyers=buyers)
