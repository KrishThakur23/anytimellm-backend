from datetime import datetime
from typing import Annotated, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models import Lead, LeadContact, User
from app.services.leads import assign, send_alerts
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


class LeadOut(BaseModel):
    id: UUID
    interest: str
    value: Optional[float]
    status: Literal["new", "contacted"]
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


class LeadUpdate(BaseModel):
    status: Literal["new", "contacted"]


def describe(lead: Lead) -> LeadOut:
    return LeadOut(
        id=lead.id, interest=lead.interest, value=lead.value, status=lead.status,
        customer_name=lead.customer.name, customer_phone=lead.customer.phone_number,
        assigned_name=lead.assigned_name, alerted_at=lead.alerted_at, alert_error=lead.alert_error,
        is_alert_waiting=lead.next_alert_at is not None, created_at=lead.created_at
    )


def find_lead(db: Session, user: User, lead_id: UUID) -> Lead:
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.business_id == user.business_id).first()
    if not lead:
        raise HTTPException(404, "Lead not found.")
    return lead


@router.get("", response_model=LeadPage)
def list_leads(
    page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    leads = db.query(Lead).filter(Lead.business_id == user.business_id)
    items = (
        leads.options(joinedload(Lead.customer)).order_by(Lead.created_at.desc())
        .offset((page - 1) * limit).limit(limit).all()
    )
    return {"items": [describe(lead) for lead in items], "total": leads.count()}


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
    lead.status = payload.status
    db.commit()
    return describe(lead)


@router.post("/{lead_id}/assign/{contact_id}", response_model=LeadOut)
async def assign_lead(
    lead_id: UUID, contact_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Passes the lead to someone, or tells them again, and reports how the alert went."""
    lead = find_lead(db, user, lead_id)
    contact = db.query(LeadContact).filter(
        LeadContact.id == contact_id, LeadContact.business_id == user.business_id
    ).first()
    if not contact:
        raise HTTPException(404, "This person is no longer on the list.")
    assign(db, lead, contact)
    db.commit()
    await send_alerts(user.business_id)
    db.refresh(lead)
    return describe(lead)
