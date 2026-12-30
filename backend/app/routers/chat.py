import logging
import jwt
from app.services.agent.graph import ModelUnavailable
from app.config import settings
from urllib.parse import quote
from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy.orm import Session
from uuid import UUID
from typing import List
from langchain_core.messages import HumanMessage, AIMessage

from app.database import request_db
from app.rate_limits import limiter
from app.models import Business, Customer, Conversation, Message
from app.schemas import ChatAttachment, ChatMessageIn, ChatMessageOut
from app.services.agent import agent_graph
from app.services.documents import MARKER, MIME_TYPES, sent_documents, shared_document
from app.services.permissions import admit_customer, trial_locked
from app.services.analytics import log_conversion_event
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/chat", tags=["Web Chat Interface"])

@router.post("/{business_id}", response_model=ChatMessageOut)
@limiter.limit("30/minute")
def chat_with_agent(
    request: Request,
    business_id: UUID,
    payload: ChatMessageIn,
    db: Session = request_db
):
    """Processes web chat messages, runs the compiled LangGraph orchestration agent, and returns the response."""
    # 1. Verify business
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")

    if trial_locked(db, business_id):
        raise HTTPException(402, "This assistant is unavailable.")

    # A self-reported phone number is not proof of ownership. Only a signed web
    # session issued for this workspace can resume a web customer.
    customer = None
    if payload.session_token:
        try:
            claims = jwt.decode(payload.session_token, settings.JWT_SECRET_KEY,
                                algorithms=[settings.JWT_ALGORITHM], audience="web-chat",
                                options={"require": ["exp", "sub", "business_id"]})
            if claims["business_id"] != str(business_id):
                raise ValueError
            customer_id = UUID(claims["sub"])
        except (jwt.PyJWTError, TypeError, ValueError):
            raise HTTPException(status_code=401, detail="Chat session expired. Start a new chat.")
        customer = db.query(Customer).filter_by(business_id=business_id, id=customer_id).first()
        if not customer:
            raise HTTPException(status_code=401, detail="Start a new chat.")

    try:
        if customer is None:
            customer = Customer(business_id=business_id, phone_number="Web chat", name="Web User")
            db.add(customer)
            db.flush()
        session_token = jwt.encode(
            {"aud": "web-chat", "business_id": str(business_id), "sub": str(customer.id),
             "exp": datetime.now(timezone.utc) + timedelta(hours=24)},
            settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM,
        )

        # 3. Get or create active Conversation
        conversation = (
            db.query(Conversation)
            .filter(
                Conversation.business_id == business_id,
                Conversation.customer_id == customer.id,
                Conversation.channel == "web",
                Conversation.status == "active"
            )
            .first()
        )
        if not conversation:
            conversation = Conversation(
                business_id=business_id,
                customer_id=customer.id,
                channel="web",
                status="active"
            )
            db.add(conversation)
            db.commit()
            db.refresh(conversation)
            
            # Log conversion event
            log_conversion_event(db, business_id, "First Conversation")

        # 4. Fetch message history for LangGraph context
        # Note: We fetch the last 15 messages to avoid blowing up context window
        history_records = (
            db.query(Message)
            .filter(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.desc())
            .limit(15)
            .all()
        )
        history_records.reverse()  # chronological order

        langchain_history = []
        for record in history_records:
            if record.content.startswith(MARKER):
                continue
            if record.sender == "customer":
                langchain_history.append(HumanMessage(content=record.content))
            else:
                langchain_history.append(AIMessage(content=record.content))

        # 5. Build input state for LangGraph
        new_human_msg = HumanMessage(content=payload.content)
        initial_state = {
            "messages": langchain_history + [new_human_msg],
            "business_id": str(business_id),
            "customer_id": str(customer.id),
            "db_results": None,
            "vector_results": None,
            "next_action": None
        }

        # 5.5 Check Billing Permissions
        if not admit_customer(db, business_id, customer.id):
            # Still log the customer message but return a polite bot unavailability message
            cust_msg = Message(
                conversation_id=conversation.id,
                sender="customer",
                content=payload.content
            )
            agent_msg = Message(
                conversation_id=conversation.id,
                sender="agent",
                content="The AI assistant is currently unavailable."
            )
            db.add(cust_msg)
            db.add(agent_msg)
            db.commit()
            db.refresh(agent_msg)
            return ChatMessageOut(
                session_token=session_token,
                sender="agent",
                content=agent_msg.content,
                created_at=agent_msg.created_at
            )

        # 6. Execute LangGraph
        db.commit()  # Release the database connection during model inference.
        result_state = agent_graph.invoke(initial_state)
        
        # Extract reply content
        agent_reply_msg = result_state["messages"][-1]
        agent_reply_text = agent_reply_msg.content
        documents = sent_documents(result_state["messages"])

        # 7. Write history logs in database
        cust_msg = Message(
            conversation_id=conversation.id,
            sender="customer",
            content=payload.content
        )
        db.add(cust_msg)
        for document in documents:
            db.add(Message(conversation_id=conversation.id, sender="agent", content=f"{MARKER}{document['name']}"))
        agent_msg = Message(
            conversation_id=conversation.id,
            sender="agent",
            content=agent_reply_text
        )
        db.add(agent_msg)
        db.commit()
        db.refresh(agent_msg)

        return ChatMessageOut(
            session_token=session_token,
            sender="agent",
            content=agent_reply_text,
            created_at=agent_msg.created_at,
            attachments=[
                ChatAttachment(name=d["name"], url=f"/api/chat/{business_id}/documents/{d['id']}") for d in documents
            ]
        )

    except ModelUnavailable:
        db.rollback()
        raise HTTPException(503, "The assistant is unavailable. Check any orders or bookings before trying again.") from None
    except Exception as e:
        db.rollback()
        logger.error(f"Error executing chat loop: {e}")
        raise HTTPException(
            status_code=500,
            detail="Could not complete this chat. Please try again."
        )


@router.get("/{business_id}/documents/{document_id}")
def download_shared_document(business_id: UUID, document_id: UUID, db: Session = request_db):
    """Downloads a file the business lets customers have. Anyone with the link can, as in the chat itself."""
    document = shared_document(db, business_id, document_id)
    if not document or not document.file:
        raise HTTPException(status_code=404, detail="This file isn't available.")
    return Response(
        document.file.content,
        media_type=MIME_TYPES[document.file_type],
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(document.file_name, safe='')}",
            "Cache-Control": "private, no-store"
        }
    )
