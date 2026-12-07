from datetime import datetime, timezone
from backend.core.database import memory_collection, _parse_object_id
from backend.core.embeddings import create_embedding
from backend.core.memory import MEMORY_CATEGORIES, normalize_key

ALLOWED_UPDATE_FIELDS = {"memory", "key", "category"}


def update_memory(user_id: str, memory_id: str, updates: dict) -> dict | None:
    """Update allowed fields of a user-owned memory document.
    - Enforces `user_id` ownership on every query and update.
    - Allowed fields: memory, key, category.
    - Normalizes `key` and validates `category` when provided.
    - Recalculates embedding if the memory text changes.
    - Updates the `updated_at` timestamp.
    - Keeps the memory `active` flag unchanged.
    Returns the updated document without the embedding field, or `None` if not found.
    """
    if not user_id:
        return None
    obj_id = _parse_object_id(memory_id)
    if not obj_id:
        return None

    set_fields = {"updated_at": datetime.now(timezone.utc)}
    for field in ALLOWED_UPDATE_FIELDS:
        if field not in updates or updates[field] is None:
            continue
        if field == "key":
            normalized_key = normalize_key(updates["key"])
            if not normalized_key:
                raise ValueError("Memory key cannot be empty")
            set_fields["key"] = normalized_key
        elif field == "category":
            cleaned_cat = str(updates["category"]).strip().lower()
            if cleaned_cat not in MEMORY_CATEGORIES:
                raise ValueError(f"Invalid memory category: {updates['category']}")
            set_fields["category"] = cleaned_cat
        elif field == "memory":
            cleaned_text = str(updates["memory"]).strip()
            if not cleaned_text:
                raise ValueError("Memory text cannot be empty")
            set_fields["memory"] = cleaned_text

    if "memory" in set_fields:
        embedding = create_embedding(set_fields["memory"]).tolist()
        set_fields["embedding"] = embedding

    result = memory_collection.update_one(
        {"_id": obj_id, "user_id": user_id},
        {"$set": set_fields},
    )
    if result.matched_count == 0:
        return None

    doc = memory_collection.find_one(
        {"_id": obj_id, "user_id": user_id},
        {"embedding": 0},
    )
    if doc:
        doc["memory_id"] = str(doc.pop("_id"))
    return doc


def get_memory(user_id: str, memory_id: str) -> dict | None:
    """Return a single active memory document owned by `user_id` without its embedding."""
    if not user_id:
        return None
    obj_id = _parse_object_id(memory_id)
    if not obj_id:
        return None
    doc = memory_collection.find_one(
        {"_id": obj_id, "user_id": user_id, "active": True},
        {"embedding": 0},
    )
    if doc:
        doc["memory_id"] = str(doc.pop("_id"))
    return doc


def delete_memory(user_id: str, memory_id: str) -> bool:
    """Permanently delete a single memory document owned by `user_id`."""
    if not user_id:
        return False
    obj_id = _parse_object_id(memory_id)
    if not obj_id:
        return False

    result = memory_collection.delete_one(
        {"_id": obj_id, "user_id": user_id},
    )
    return result.deleted_count > 0


def delete_all_memories(user_id: str) -> int:
    """Permanently delete all memory documents owned by `user_id`."""
    if not user_id:
        return 0
    result = memory_collection.delete_many(
        {"user_id": user_id},
    )
    return result.deleted_count


def deactivate_memory(user_id: str, memory_id: str) -> bool:
    """Backward-compatible alias that deletes a single memory owned by `user_id`."""
    return delete_memory(user_id, memory_id)


def deactivate_all_memories(user_id: str) -> int:
    """Backward-compatible alias that deletes all memories owned by `user_id`."""
    return delete_all_memories(user_id)
