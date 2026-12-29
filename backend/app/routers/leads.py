from datetime import date, datetime
from sqlalchemy import case, func, or_
from typing import Annotated, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.services.calendar import local_now
from app.models import Business, Customer, Lead, LeadContact, User
from app.services.leads import assign, send_alerts, set_stage
from app.services.security import get_current_user
from app.services.whatsapp import whatsapp_contact

router = APIRouter(prefix="/api/leads", tags=["Leads"])

MAX_CONTACTS = 50


class ContactIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    phone: str
    min_value: float = Field(default=0, ge=0, lt=10 ** 10) # this contact gets leads worth at least this much


class ContactOut(BaseModel):
    id: UUID
    name: str
    phone: str
    min_value: float

    class Config:
        from_attributes = True


Stage = Literal["new", "contacted", "won", "lost"]


class LeadOut(BaseModel):
    id: UUID
    interest: str
    value: Optional[float]
    status: Stage
    follow_up_on: Optional[date]
    notes: Optional[str]
    customer_name: Optional[str]
    customer_phone: str
    assigned_name: Optional[str]
    alerted_at: Optional[datetime]
    alert_error: Optional[str]
    is_alert_waiting: bool
    created_at: datetime


class LeadPage(BaseModel):
    items: List[LeadOut]
    total: int
    counts: dict[str, int]
    open_value: float
    business_today: date


class LeadUpdate(BaseModel):
    status: Optional[Stage] = None
    follow_up_on: Optional[date] = None
    notes: Optional[str] = Field(None, max_length=2000)


def describe(lead: Lead) -> LeadOut:
    return LeadOut(
        id=lead.id, interest=lead.interest, value=lead.value, status=lead.status,
        follow_up_on=lead.follow_up_on, notes=lead.notes,
        customer_name=lead.customer.name, customer_phone=lead.customer.phone_number,
        assigned_name=lead.assigned_name, alerted_at=lead.alerted_at, alert_error=lead.alert_error,
        is_alert_waiting=lead.next_alert_at is not None, created_at=lead.created_at
    )


def find_lead(db: Session, user: User, lead_id: UUID) -> Lead:
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.business_id == user.business_id).with_for_update().first()
    if not lead:
        raise HTTPException(404, "Lead not found.")
    return lead


@router.get("", response_model=LeadPage)
def list_leads(
    page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100),
    q: str = Query("", max_length=100),
    stage: Literal["all", "open", "new", "contacted", "won", "lost", "due", "unassigned"] = "all",
    sort: Literal["latest", "value", "follow_up"] = "latest",
    today: Optional[date] = None,
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    business_today = local_now(db.get(Business, user.business_id)).date()
    leads = db.query(Lead).filter(Lead.business_id == user.business_id)
    term = q.strip().lower()
    if term:
        leads = leads.join(Lead.customer).filter(Customer.business_id == user.business_id, or_(*(
            func.lower(column).contains(term, autoescape=True)
            for column in (Customer.name, Customer.phone_number, Lead.interest, Lead.assigned_name, Lead.notes)
        )))
    active = Lead.status.in_(("new", "contacted"))
    filters = {name: Lead.status == name for name in ("new", "contacted", "won", "lost")}
    filters.update(open=active, due=active & (Lead.follow_up_on <= (today or business_today)),
                   unassigned=active & Lead.assigned_phone.is_(None))
    totals = leads.with_entities(
        func.count(), *(func.count(case((condition, 1))) for condition in filters.values()),
        func.sum(case((active, Lead.value), else_=0))
    ).one()
    counts = dict(zip(["all", *filters], totals[:-1]))
    if stage != "all":
        leads = leads.filter(filters[stage])
    if sort == "value":
        leads = leads.order_by(Lead.value.desc().nullslast())
    elif sort == "follow_up":
        leads = leads.order_by(
            case((active & (Lead.follow_up_on <= (today or business_today)), 0),
                 ((Lead.status == "new") & Lead.follow_up_on.is_(None), 1), (active, 2), else_=3),
            Lead.follow_up_on.asc().nullslast(), Lead.value.desc().nullslast()
        )
    items = (
        leads.options(joinedload(Lead.customer)).order_by(Lead.created_at.desc(), Lead.id.desc())
        .offset((page - 1) * limit).limit(limit).all()
    )
    return {"items": [describe(lead) for lead in items], "total": counts[stage],
            "business_today": business_today, "counts": counts, "open_value": totals[-1] or 0}


@router.get("/contacts", response_model=List[ContactOut])
def list_contacts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return (
        db.query(LeadContact).filter(LeadContact.business_id == user.business_id)
        .order_by(LeadContact.min_value.desc(), LeadContact.name).all()
    )


@router.post("/contacts", response_model=ContactOut, status_code=201)
def add_contact(payload: ContactIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    contacts = db.query(LeadContact).filter(LeadContact.business_id == user.business_id).all()
    phone = whatsapp_contact(payload.phone)
    if not phone or not phone.isdigit():
        raise HTTPException(400, "Enter the full phone number, including the country code.")
    if any(contact.phone == phone for contact in contacts):
        raise HTTPException(400, "This number is already on the list.")
    if len(contacts) >= MAX_CONTACTS:
        raise HTTPException(400, f"You can add up to {MAX_CONTACTS} people.")
    contact = LeadContact(business_id=user.business_id, name=payload.name, phone=phone, min_value=payload.min_value)
    db.add(contact)
    db.commit()
    return contact


@router.delete("/contacts/{contact_id}", status_code=204)
def remove_contact(contact_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    contact = db.query(LeadContact).filter(
        LeadContact.id == contact_id, LeadContact.business_id == user.business_id
    ).first()
    if not contact:
        raise HTTPException(404, "This person is no longer on the list.")
    # Someone who left must not get the alerts that are still waiting either.
    db.query(Lead).filter(
        Lead.business_id == user.business_id, Lead.assigned_phone == contact.phone, Lead.next_alert_at.isnot(None)
    ).update(
        {"next_alert_at": None, "alert_error": f"{contact.name} was removed before the alert was sent."[:255]},
        synchronize_session=False
    )
    db.delete(contact)
    db.commit()


@router.patch("/{lead_id}", response_model=LeadOut)
def change_status(
    lead_id: UUID, payload: LeadUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    lead = find_lead(db, user, lead_id)
    if not payload.model_fields_set or ("status" in payload.model_fields_set and not payload.status):
        raise HTTPException(422, "Choose a stage or edit the follow-up.")
    if payload.status:
        set_stage(db, lead, payload.status)
    if "notes" in payload.model_fields_set:
        lead.notes = (payload.notes or "").strip() or None
    if "follow_up_on" in payload.model_fields_set:
        lead.auto_follow_up = False
        lead.follow_up_on = payload.follow_up_on
    if lead.status in ("won", "lost"):
        if payload.follow_up_on:
            raise HTTPException(422, "Reopen this lead before scheduling a follow-up.")
        lead.follow_up_on = None
        lead.next_alert_at = None
    db.commit()
    return describe(lead)


@router.post("/{lead_id}/assign/{contact_id}", response_model=LeadOut)
async def assign_lead(
    lead_id: UUID, contact_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Passes the lead to someone, or tells them again, and reports how the alert went."""
    lead = find_lead(db, user, lead_id)
    if lead.status in ("won", "lost"):
        raise HTTPException(409, "Reopen this lead before assigning it.")
    contact = db.query(LeadContact).filter(
        LeadContact.id == contact_id, LeadContact.business_id == user.business_id
    ).first()
    if not contact:
        raise HTTPException(404, "This person is no longer on the list.")
    business_id = user.business_id
    assign(db, lead, contact)
    db.commit()
    await send_alerts(business_id)
    db.refresh(lead)
    return describe(lead)
