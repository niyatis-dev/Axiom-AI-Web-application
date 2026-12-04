from datetime import datetime, timezone
from backend.core.database import memory_collection
from backend.core.embeddings import create_embedding

MEMORY_CATEGORIES = {
    "instruction",
    "preference",
    "goal",
    "profession",
    "education",
    "skill",
    "personal",
    "hobby",
    "past_profession",
    "other",
}

CATEGORY_ALIASES = {
    "important personal facts": "personal",
    "personality": "preference",
    "behavioral": "instruction",
    "behavior": "instruction",
    "rule": "instruction",
}

DEFAULT_MIN_SEARCH_SCORE = 0.60


def normalize_category(category: str | None) -> str:
    if not category:
        return "other"
    cleaned = str(category).strip().lower()
    cleaned = CATEGORY_ALIASES.get(cleaned, cleaned)
    return cleaned if cleaned in MEMORY_CATEGORIES else "other"


def normalize_key(key: str | None) -> str:
    if not key:
        return ""
    normalized = "_".join(str(key).strip().lower().replace("-", "_").split())
    if len(normalized) > 2 and normalized.endswith("s") and not normalized.endswith("ss"):
        normalized = normalized[:-1]
    return normalized


def save_memory(user_id, text):
    memory_text = (text.get("memory") or "").strip()
    if not memory_text:
        return None

    key = normalize_key(text.get("key"))
    category = normalize_category(text.get("category"))
    memory_type = text.get("memory_type") or "single_value"
    confidence = text.get("confidence", 1.0)

    active_docs = list(
        memory_collection.find(
            {"user_id": user_id, "active": True},
            {"_id": 1, "key": 1, "memory": 1},
        )
    )

    matching_ids = []
    for doc in active_docs:
        doc_key = normalize_key(doc.get("key"))
        if doc_key == key:
            matching_ids.append(doc["_id"])
            if (doc.get("memory") or "").strip().lower() == memory_text.lower():
                return None

    if memory_type == "single_value" and matching_ids:
        memory_collection.update_many(
            {"_id": {"$in": matching_ids}},
            {"$set": {"active": False, "updated_at": datetime.now(timezone.utc)}},
        )

    embedding = create_embedding(memory_text)
    now = datetime.now(timezone.utc)

    memory = {
        "user_id": user_id,
        "memory": memory_text,
        "category": category,
        "key": key,
        "memory_type": memory_type,
        "confidence": confidence,
        "active": True,
        "created_at": now,
        "updated_at": now,
        "embedding": embedding.tolist(),
    }

    result = memory_collection.insert_one(memory)
    return str(result.inserted_id)


def search_memories(
    user_id,
    query,
    category=None,
    limit: int = 5,
    min_score: float | None = DEFAULT_MIN_SEARCH_SCORE,
):
    query_embedding = create_embedding(query)
    filter_query = {
        "user_id": user_id,
        "active": True,
    }

    if category:
        filter_query["category"] = category

    pipeline = [
        {
            "$vectorSearch": {
                "index": "memory_vector_index",
                "path": "embedding",
                "queryVector": query_embedding.tolist(),
                "numCandidates": max(100, limit * 20),
                "limit": limit,
                "filter": filter_query,
            }
        },
        {
            "$project": {
                "_id": 0,
                "memory": 1,
                "category": 1,
                "key": 1,
                "memory_type": 1,
                "confidence": 1,
                "created_at": 1,
                "updated_at": 1,
                "score": {"$meta": "vectorSearchScore"},
            }
        },
    ]
    results = list(memory_collection.aggregate(pipeline))
    if min_score is not None:
        results = [r for r in results if (r.get("score") or 0.0) >= min_score]
    return results