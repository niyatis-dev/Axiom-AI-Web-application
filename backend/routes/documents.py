import os
import re
import base64
import logging
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Query, Depends, status
from fastapi.responses import Response
from backend.core.security import get_current_username
from backend.core.document_processor import (
    process_document,
    SUPPORTED_EXTENSIONS,
    get_extension,
    get_document_raw_bytes,
    get_document_file_type,
    resolve_document_mime_type,
)
from backend.core.database import (
    save_document,
    get_document,
    get_user_documents,
    delete_document,
    get_conversation,
    resolve_document_source_conversation,
    _compute_document_size_bytes,
    get_generated_file,
)

router = APIRouter()
logger = logging.getLogger(__name__)

MAX_UPLOAD_SIZE_MB = int(os.getenv("MAX_UPLOAD_SIZE_MB", 10))
MAX_UPLOAD_SIZE_BYTES = MAX_UPLOAD_SIZE_MB * 1024 * 1024
MAX_TEXT_PREVIEW_CHARS = 50_000


def _serialize_datetime(value) -> Optional[str]:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return None


def _serialize_library_document(doc: dict) -> dict:
    filename = doc.get("filename", "")
    doc_type = doc.get("type", "")
    mime_type = resolve_document_mime_type(filename, doc.get("mime_type"), doc_type)
    size_bytes = doc.get("size_bytes")
    if not isinstance(size_bytes, int):
        size_bytes = _compute_document_size_bytes(doc)

    return {
        "document_id": doc["document_id"],
        "filename": filename,
        "type": doc_type,
        "file_type": get_document_file_type(filename, mime_type, doc_type),
        "mime_type": mime_type,
        "size_bytes": size_bytes,
        "created_at": _serialize_datetime(doc.get("created_at")),
        "source_conversation": doc.get("source_conversation"),
    }


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_document(
    file: UploadFile = File(...),
    conversation_id: Optional[str] = Form(None),
    username: str = Depends(get_current_username)
):
    validated_conversation_id = None
    if conversation_id and conversation_id.strip():
        conv = get_conversation(conversation_id.strip(), user_id=username)
        if not conv:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found",
            )
        validated_conversation_id = conv["conversation_id"]

    # Extension validation
    ext = get_extension(file.filename)
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file extension: {ext}. Supported extensions are: {', '.join(SUPPORTED_EXTENSIONS)}"
        )
    
    # Read content to check size and process
    content_bytes = await file.read()
    if len(content_bytes) > MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds maximum upload size of {MAX_UPLOAD_SIZE_MB}MB"
        )
    if len(content_bytes) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File is empty"
        )
        
    # Reset file cursor for the processor
    await file.seek(0)
    
    try:
        # Process document
        processed_data = await process_document(file)
        resolved_mime = resolve_document_mime_type(
            file.filename,
            processed_data.get("mime_type"),
            processed_data["type"],
        )

        save_kwargs = {
            "user_id": username,
            "filename": file.filename,
            "mime_type": resolved_mime,
            "doc_type": processed_data["type"],
            "content": processed_data["content"],
            "raw_bytes": processed_data.get("raw_bytes"),
            "size_bytes": len(content_bytes),
        }
        if validated_conversation_id:
            save_kwargs["source_conversation_id"] = validated_conversation_id

        # Save to database
        doc = save_document(**save_kwargs)
        
        # Log observability data
        logger.info(
            "[Document Agent] upload processed: document_id=%s extension=%s mime_type=%s strategy=%s size_bytes=%s",
            doc["document_id"],
            ext,
            doc["mime_type"],
            doc["type"],
            len(content_bytes),
        )
        
        return {
            "document_id": doc["document_id"],
            "filename": doc["filename"],
            "type": doc["type"],
            "file_type": get_document_file_type(doc["filename"], doc.get("mime_type"), doc["type"]),
            "mime_type": doc.get("mime_type", ""),
            "size_bytes": len(content_bytes),
        }
        
    except ValueError as e:
        logger.warning(
            "[Document Agent] upload rejected: filename=%s extension=%s reason=%s",
            file.filename,
            ext,
            str(e),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.exception(
            "[Document Agent] upload processing failed: filename=%s extension=%s exception_type=%s",
            file.filename,
            ext,
            type(e).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The document could not be processed. Verify that the file is valid and try again.",
        )


def _safe_download_filename(filename: str) -> str:
    base = os.path.basename(filename or "edited_file")
    cleaned = re.sub(r'[^A-Za-z0-9._-]+', "_", base).strip("._")
    return cleaned or "edited_file"


@router.get("")
def list_user_documents(
    q: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    file_type: Optional[str] = Query(None),
    username: str = Depends(get_current_username),
):
    """List all uploaded documents and images owned by the authenticated user."""
    normalized_type = type.strip().lower() if type else None
    if normalized_type in ("all", ""):
        normalized_type = None
    if normalized_type and normalized_type not in ("image", "text"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid document type filter. Allowed values: image, text",
        )

    docs = get_user_documents(username)
    items = [_serialize_library_document(doc) for doc in docs]

    if normalized_type:
        items = [item for item in items if item["type"] == normalized_type]

    if file_type and file_type.strip():
        target_format = file_type.strip().lower()
        items = [item for item in items if item["file_type"].lower() == target_format]

    if q and q.strip():
        needle = q.strip().lower()
        items = [
            item
            for item in items
            if needle in (item["filename"] or "").lower()
            or needle in (item["file_type"] or "").lower()
            or needle in ((item.get("source_conversation") or {}).get("title") or "").lower()
        ]

    return items


@router.get("/generated/{file_id}/preview")
def get_generated_file_preview(
    file_id: str,
    username: str = Depends(get_current_username),
):
    gen = get_generated_file(file_id, user_id=username)
    if not gen:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Generated file not found",
        )

    payload = {
        "file_id": gen["file_id"],
        "filename": gen["filename"],
        "type": gen.get("type", ""),
        "mime_type": gen.get("mime_type", ""),
        "size_bytes": gen.get("size_bytes", 0),
    }
    if gen.get("type") == "image":
        raw_bytes = bytes(gen.get("content") or b"")
        payload["content"] = base64.b64encode(raw_bytes).decode("ascii")
    elif gen.get("preview_text") is not None:
        payload["preview_text"] = gen["preview_text"]
    return payload


@router.get("/generated/{file_id}/download")
def download_generated_file(
    file_id: str,
    username: str = Depends(get_current_username),
):
    gen = get_generated_file(file_id, user_id=username)
    if not gen:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Generated file not found",
        )

    raw_bytes = bytes(gen.get("content") or b"")
    safe_name = _safe_download_filename(gen.get("filename", "edited_file"))
    mime_type = gen.get("mime_type") or "application/octet-stream"
    return Response(
        content=raw_bytes,
        media_type=mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{document_id}/preview")
def get_document_detail_preview(
    document_id: str,
    username: str = Depends(get_current_username),
):
    """Return full metadata and preview content for an uploaded document or image."""
    doc = get_document(document_id, user_id=username)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    doc["source_conversation"] = resolve_document_source_conversation(doc, user_id=username)
    payload = _serialize_library_document(doc)
    _, is_exact_original = get_document_raw_bytes(doc)
    payload["has_exact_original"] = is_exact_original

    if doc.get("type") == "image":
        payload["content"] = doc.get("content", "")
    else:
        text_content = doc.get("content") or ""
        payload["total_characters"] = len(text_content)
        payload["preview_truncated"] = len(text_content) > MAX_TEXT_PREVIEW_CHARS
        payload["preview_text"] = text_content[:MAX_TEXT_PREVIEW_CHARS]

    return payload


@router.get("/{document_id}/download")
def download_uploaded_document(
    document_id: str,
    inline: bool = Query(False),
    username: str = Depends(get_current_username),
):
    """Download or view the original uploaded file owned by the authenticated user."""
    doc = get_document(document_id, user_id=username)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )

    raw_bytes, is_exact_original = get_document_raw_bytes(doc)
    if raw_bytes is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Original file content is unavailable",
        )

    filename = doc.get("filename") or "uploaded_file"
    ext = get_extension(filename)
    if not is_exact_original and ext in (".pdf", ".docx"):
        stem, _ = os.path.splitext(filename)
        safe_name = _safe_download_filename(f"{stem}_extracted.txt")
        mime_type = "text/plain; charset=utf-8"
    else:
        safe_name = _safe_download_filename(filename)
        mime_type = resolve_document_mime_type(filename, doc.get("mime_type"), doc.get("type"))

    disposition = "inline" if inline else "attachment"
    return Response(
        content=raw_bytes,
        media_type=mime_type,
        headers={
            "Content-Disposition": f'{disposition}; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/{document_id}")
def delete_uploaded_document(
    document_id: str,
    username: str = Depends(get_current_username),
):
    """Delete an uploaded file belonging to the authenticated user."""
    deleted = delete_document(document_id, user_id=username)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found",
        )
    return {
        "message": "Document deleted successfully",
        "document_id": document_id,
    }


@router.get("/{document_id}")
def get_document_preview(
    document_id: str,
    username: str = Depends(get_current_username)
):
    doc = get_document(document_id, user_id=username)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found"
        )

    payload = {
        "document_id": doc["document_id"],
        "filename": doc["filename"],
        "type": doc.get("type", ""),
        "mime_type": doc.get("mime_type", ""),
        "file_type": get_document_file_type(
            doc.get("filename", ""),
            doc.get("mime_type"),
            doc.get("type"),
        ),
    }
    if isinstance(doc.get("size_bytes"), int):
        payload["size_bytes"] = doc["size_bytes"]
    created_at = _serialize_datetime(doc.get("created_at"))
    if created_at:
        payload["created_at"] = created_at
    if doc.get("type") == "image":
        payload["content"] = doc.get("content", "")
    return payload
