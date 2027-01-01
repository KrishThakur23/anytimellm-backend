import logging
import httpx
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status, Query
from sqlalchemy.orm import Session
from uuid import UUID
from typing import List, Optional

from app.database import request_db
from app.models import Document, DocumentFile, Business
from app.schemas import DocumentOut, PaginatedDocument
from app.services.parser import parser_registry
from app.services.vector_db import index_document_text, delete_document_vectors
from app.services.security import get_current_user, is_ssrf_safe_url
from app.services.documents import MIME_TYPES
from app.services.menu_import import FOOD, extract_menu, menu_text, sync_menu
from app.services.analytics import log_conversion_event
from app.services.permissions import check_document_limit
from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ingest", tags=["Document & URL Ingestion"])

async def validate_document_content(text: str, business_name: str, business_type: str) -> tuple[bool, str]:
    """
    Uses Gemini/GPT to validate if the extracted text makes sense as a catalog, menu, pricing list,
    or business knowledge document for the given business.
    Returns (is_valid, reason).
    """
    from langchain_core.messages import SystemMessage, HumanMessage
    from app.config import settings
    import json
    import re
    
    # Trim text to prevent token overflow (4000 characters is plenty for verification)
    sample_text = text[:4000]
    
    system_prompt = (
        "You are an AI document verification assistant. Your job is to analyze the text extracted from an uploaded document (such as a catalog, menu, price list, inventory, or service list) "
        "and determine if it is a relevant business document for a specific business, or if it is a completely unrelated, random file (such as a personal photo, selfie, random screenshot, generic meme, or unrelated chat log).\n\n"
        "You must respond in raw JSON format using the following structure:\n"
        "{\n"
        "  \"is_valid\": true or false,\n"
        "  \"reason\": \"a brief message explaining why it is valid or why it is invalid/doesn't make sense\"\n"
        "}"
    )
    
    user_prompt = (
        f"Business Name: {business_name}\n"
        f"Business Industry/Type: {business_type}\n\n"
        f"Extracted Document Text:\n"
        f"\"\"\"\n"
        f"{sample_text}\n"
        f"\"\"\"\n\n"
        f"Is this a valid catalog, menu, price list, inventory, or relevant business knowledge document for this business? Return the JSON response."
    )
    
    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=user_prompt)
    ]
    
    llm = None
    if settings.GEMINI_API_KEY:
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
            llm = ChatGoogleGenerativeAI(
                model="gemini-2.5-flash",
                google_api_key=settings.GEMINI_API_KEY,
                temperature=0.0,
                max_retries=1
            )
        except Exception as e:
            logger.error(f"Failed to load LangChain ChatGoogleGenerativeAI: {e}")
            
    if not llm and settings.OPENAI_API_KEY:
        try:
            from langchain_openai import ChatOpenAI
            llm = ChatOpenAI(
                model="gpt-4o-mini",
                api_key=settings.OPENAI_API_KEY,
                temperature=0.0,
                max_retries=1
            )
        except Exception as e:
            logger.error(f"Failed to load LangChain ChatOpenAI: {e}")
            
    if not llm:
        # If no LLM available, allow the file to pass
        return True, "No LLM available for validation"
        
    try:
        response = await llm.ainvoke(messages)
        content = response.content
        
        # Parse JSON
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.DOTALL)
        if match:
            parsed = json.loads(match.group(1))
        else:
            parsed = json.loads(content.strip())
            
        is_valid = bool(parsed.get("is_valid", True))
        reason = str(parsed.get("reason", ""))
        return is_valid, reason
    except Exception as e:
        logger.error(f"Error validating document content via LLM: {e}")
        # Fail open in case of unexpected errors so user is not blocked
        return True, "Validation skipped due to system error"


@router.post("/file", response_model=DocumentOut, status_code=status.HTTP_202_ACCEPTED)
async def upload_document_file(
    business_id: UUID = Form(...),
    file: UploadFile = File(...),
    business_name: Optional[str] = Form(None),
    business_type: Optional[str] = Form(None),
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Uploads a file (PDF, TXT, Image), extracts text using local parsers/OCR, and indexes embeddings into Pinecone."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    # 1. Verify business exists
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")

    if not check_document_limit(db, business_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You have reached the maximum number of documents allowed for your plan."
        )

    restaurant = (business_type or biz.business_type or "").strip().casefold() in FOOD
    filename = file.filename or "unknown_file"
    ext = filename.split(".")[-1].lower() if "." in filename else "txt"
    
    # Create database placeholder log
    db_doc = Document(
        business_id=business_id,
        file_name=filename,
        file_type=ext,
        status="processing"
    )
    db.add(db_doc)
    db.flush()
    document_id = str(db_doc.id)
    db.commit()
    
    try:
        # Read file bytes
        file_bytes = await file.read()
        
        # 2. Extract content using registered parsers
        parser = parser_registry.get_parser(ext)
        # Postgres can't store NUL characters, which some PDFs contain.
        dishes = None
        visual = ext in {"png", "jpg", "jpeg", "pdf"}
        if restaurant and visual:
            dishes = await run_in_threadpool(extract_menu, file_bytes, ext, "")
        if dishes:
            extracted_text = menu_text(dishes)
        else:
            extracted_text = (await run_in_threadpool(parser.parse, file_bytes, filename)).replace("\0", "").strip()
            if restaurant and not visual and extracted_text and not extracted_text.startswith("[Error"):
                dishes = await run_in_threadpool(extract_menu, file_bytes, ext, extracted_text)

        
        can_share = ext in MIME_TYPES
        if extracted_text.startswith("[Error") or (not extracted_text and not can_share):
            raise ValueError(extracted_text or "No text could be extracted.")
            
        # Check document relevance via LLM if profile context is supplied
        if not dishes and extracted_text and business_name and business_type:
            is_valid, reason = await validate_document_content(extracted_text, business_name, business_type)
            if not is_valid:
                db_doc.status = "failed"
                db.commit()
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"doesn't make any sense: {reason}"
                )

        # Create summary (e.g. first 200 characters)
        summary = extracted_text[:200] + ("..." if len(extracted_text) > 200 else "")
        if not extracted_text:
            summary = "No text could be read from this file, so the assistant can't answer questions from it. It can still send it to customers."
        
        # 3. Save text inside Relational Database
        db_doc.raw_content = extracted_text
        db_doc.summary = summary
        db_doc.status = "completed"
        if dishes:
            sync_menu(db, db_doc, dishes)
        elif restaurant and dishes is None:
            db_doc.summary = "Menu import unavailable. Check Product Catalog before taking orders. " + summary
        if can_share:
            db_doc.file = DocumentFile(content=file_bytes)
            db_doc.file_size = len(file_bytes)
        db.commit()
        
        # 4. Generate Embeddings & index in Pinecone
        if extracted_text:
            await run_in_threadpool(
                index_document_text,
                text=extracted_text,
                business_id=str(business_id),
                document_id=document_id,
                file_name=filename
            )
        
        # Log conversion event
        log_conversion_event(db, business_id, "Knowledge Uploaded")
        
        return db_doc
        
    except HTTPException as he:
        raise he
    except Exception as e:
        logger.warning("Document import failed (%s)", type(e).__name__)
        db.rollback()
        db_doc.status = "failed"
        db.commit()
        raise HTTPException(
            status_code=500,
            detail="Document import failed. Check the format and try again."
        )


@router.post("/url", response_model=DocumentOut, status_code=status.HTTP_202_ACCEPTED)
async def crawl_website_url(
    business_id: UUID = Form(...),
    url: str = Form(...),
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Crawls a website URL, scrapes text content via HTML parser, and indexes embeddings into Pinecone."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    # Verify business exists
    biz = db.query(Business).filter(Business.id == business_id).first()
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found.")
        
    db.rollback()
    if not await run_in_threadpool(is_ssrf_safe_url, url):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Access denied: URL resolves to a restricted local or private subnet."
        )
        
    if not check_document_limit(db, business_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You have reached the maximum number of documents allowed for your plan."
        )
        
    db_doc = Document(
        business_id=business_id,
        file_name=url,
        file_type="html",
        status="processing"
    )
    db.add(db_doc)
    db.flush()
    document_id = str(db_doc.id)
    db.commit()
    
    try:
        # Fetch page content
        headers = {"User-Agent": "Mozilla/5.0 AnytimeLLM Bot"}
        headers["Accept-Encoding"] = "identity"
        data = bytearray()
        async with httpx.AsyncClient(trust_env=False, timeout=15.0) as client:
            async with client.stream("GET", url, headers=headers) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ValueError("Unsupported compression")
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > 5 * 1024 * 1024:
                        raise ValueError("Page too large")
                    data.extend(chunk)
        parser = parser_registry.get_parser("html")
        extracted_text = await run_in_threadpool(parser.parse, bytes(data), url)

        summary = f"Scraped website content from: {url}"
        
        # Update db document
        db_doc.raw_content = extracted_text
        db_doc.summary = summary
        db_doc.status = "completed"
        db.commit()
        
        # Ingest to vector index
        await run_in_threadpool(
            index_document_text,
            text=extracted_text,
            business_id=str(business_id),
            document_id=document_id,
            file_name=url
        )
        
        # Log conversion event
        log_conversion_event(db, business_id, "Knowledge Uploaded")
        
        return db_doc
        
    except Exception as e:
        logger.warning("Website import failed (%s)", type(e).__name__)
        db.rollback()
        db_doc.status = "failed"
        db.commit()
        raise HTTPException(
            status_code=500,
            detail="Website import failed. Check the URL and the 5 MiB page limit."
        )


@router.get("/{business_id}", response_model=PaginatedDocument)
def list_business_documents(
    business_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Fetch status and list of documents uploaded by the tenant."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
        
    total = db.query(Document).filter(Document.business_id == business_id).count()
    items = (
        db.query(Document)
        .filter(Document.business_id == business_id)
        .order_by(Document.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit
    }

class DocumentUpdate(BaseModel):
    is_shared: bool

@router.patch("/{business_id}/documents/{document_id}", response_model=DocumentOut)
def update_business_document(
    business_id: UUID,
    document_id: UUID,
    payload: DocumentUpdate,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Sets whether the assistant may send the file to customers."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
    doc = db.query(Document).filter(Document.business_id == business_id, Document.id == document_id).first()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
    if payload.is_shared and doc.file_size is None:
        raise HTTPException(status_code=400, detail="There is no file to send. Upload it again, then share it.")
    doc.is_shared = payload.is_shared
    db.commit()
    return doc

@router.delete("/{business_id}/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_business_document(
    business_id: UUID,
    document_id: UUID,
    current_user = Depends(get_current_user),
    db: Session = request_db
):
    """Deletes a business document from the database and removes its vectors from the vector store."""
    if current_user.business_id != business_id:
        raise HTTPException(status_code=403, detail="Not authorized to access this business.")
        
    doc = db.query(Document).filter(
        Document.business_id == business_id,
        Document.id == document_id
    ).first()
    
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found.")
        
    try:
        # 1. Delete vectors
        delete_document_vectors(str(business_id), str(document_id))
        
        # 2. Delete database record
        db.delete(doc)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to delete document {document_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete document.")
