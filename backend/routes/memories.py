import re
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from backend.core.database import get_active_memories
from backend.core.memory import MEMORY_CATEGORIES, normalize_key, save_memory
from backend.core.memory_operations import (
    delete_all_memories,
    delete_memory,
    get_memory,
    update_memory,
)
from backend.core.security import get_current_username

router = APIRouter(prefix="/memories", tags=["memories"])

# Allowed categories for filtering
ALLOWED_CATEGORIES = MEMORY_CATEGORIES


class CreateMemoryRequest(BaseModel):
    memory: str
    category: str = "instruction"
    key: Optional[str] = None
    memory_type: Literal["single_value", "multi_value"] = "multi_value"


class UpdateMemoryRequest(BaseModel):
    memory: Optional[str] = None
    category: Optional[str] = None
    key: Optional[str] = None


def _derive_memory_key(memory_text: str, category: str) -> str:
    words = re.findall(r"[a-z0-9]+", memory_text.lower())
    if words:
        return normalize_key("_".join(words[:4]))
    return normalize_key(category) or "memory"


@router.get("")
def list_active_memories(
    category: Optional[str] = None,
    username: str = Depends(get_current_username)
):
    """Return active memories for a user.
    Optional ``category`` filters results; only known categories are accepted.
    Embeddings are omitted for payload size.
    """
    if category and category not in ALLOWED_CATEGORIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid category '{category}'. Allowed: {sorted(ALLOWED_CATEGORIES)}"
        )
    try:
        memories = get_active_memories(username, category)
        return memories
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to retrieve memories: {str(e)}"
        )


@router.post("", status_code=status.HTTP_201_CREATED)
def create_user_memory(
    request: CreateMemoryRequest,
    username: str = Depends(get_current_username),
):
    cleaned_memory = request.memory.strip()
    if not cleaned_memory:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Memory text cannot be empty",
        )

    cleaned_category = request.category.strip().lower()
    if cleaned_category not in ALLOWED_CATEGORIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid category '{request.category}'. Allowed: {sorted(ALLOWED_CATEGORIES)}",
        )

    derived_key = normalize_key(request.key) if request.key else _derive_memory_key(cleaned_memory, cleaned_category)
    if not derived_key:
        derived_key = _derive_memory_key(cleaned_memory, cleaned_category)

    try:
        memory_id = save_memory(
            username,
            {
                "memory": cleaned_memory,
                "category": cleaned_category,
                "key": derived_key,
                "memory_type": request.memory_type,
                "confidence": 1.0,
            },
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to save memory: {str(e)}",
        )

    if not memory_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This memory already exists.",
        )

    created = get_memory(username, memory_id)
    if created:
        return created
    return {
        "memory_id": memory_id,
        "memory": cleaned_memory,
        "category": cleaned_category,
        "key": derived_key,
        "memory_type": request.memory_type,
    }


@router.patch("/{memory_id}")
def edit_user_memory(
    memory_id: str,
    request: UpdateMemoryRequest,
    username: str = Depends(get_current_username),
):
    updates = request.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No update fields provided",
        )

    try:
        updated = update_memory(username, memory_id, updates)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update memory: {str(e)}",
        )

    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found",
        )
    return updated


@router.delete("/{memory_id}")
def remove_user_memory(
    memory_id: str,
    username: str = Depends(get_current_username),
):
    deleted = delete_memory(username, memory_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found",
        )
    return {"message": "Memory deleted", "memory_id": memory_id}


@router.delete("")
def clear_user_memories(
    username: str = Depends(get_current_username),
):
    deleted_count = delete_all_memories(username)
    return {"message": "All memories cleared", "deleted_count": deleted_count}
