"""Uploaded files that the assistant may send to customers."""
from typing import List, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Document

# What each kind of file is called when it is sent. Other kinds can't be shared.
MIME_TYPES = {
    "pdf": "application/pdf",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "csv": "text/csv",
    "txt": "text/plain",
}

# How a sent file appears in the chat history.
MARKER = "[Document] "


def shared_documents(db: Session, business_id: UUID) -> List[Document]:
    return (
        db.query(Document)
        .filter(Document.business_id == business_id, Document.is_shared == True, Document.file_size.isnot(None))
        .order_by(Document.created_at)
        .all()
    )


def shared_document(db: Session, business_id: UUID, document_id: UUID) -> Optional[Document]:
    return (
        db.query(Document)
        .filter(Document.id == document_id, Document.business_id == business_id, Document.is_shared == True)
        .first()
    )


def sent_documents(messages) -> List[dict]:
    """The files the agent decided to send, as {"id", "name"}, from the messages of one run."""
    found = {}
    for message in messages:
        artifact = getattr(message, "artifact", None)
        if artifact and "document_id" in artifact:
            found[artifact["document_id"]] = {"id": artifact["document_id"], "name": artifact["name"]}
    return list(found.values())
