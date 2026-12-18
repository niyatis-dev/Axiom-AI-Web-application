from dotenv import load_dotenv
from pymongo import MongoClient
from bson.objectid import ObjectId
from bson.binary import Binary
from datetime import datetime, timezone
import os

load_dotenv()

import certifi

mongo_client = MongoClient(
    os.getenv("MONGODB_URI"),
    tlsCAFile=certifi.where()
)

db = mongo_client["ai_chatbot"]

conversation_collection = db["conversations"]
memory_collection = db["memories"]
users_collection = db["users"]
settings_collection = db["settings"]
password_reset_collection = db["password_resets"]
document_collection = db["documents"]
generated_file_collection = db["generated_files"]

try:
    generated_file_collection.create_index("created_at", expireAfterSeconds=7 * 24 * 3600)
except Exception:
    pass

def _parse_object_id(id_str: str):
    try:
        return ObjectId(id_str)
    except Exception:
        return None

def create_conversation(user_id: str, title: str = "New Chat") -> dict:
    now = datetime.now(timezone.utc)
    new_doc = {
        "user_id": user_id,
        "title": title if title else "New Chat",
        "created_at": now,
        "updated_at": now,
        "last_message": "",
        "messages": []
    }
    result = conversation_collection.insert_one(new_doc)
    doc_id = str(result.inserted_id)
    new_doc["_id"] = doc_id
    new_doc["conversation_id"] = doc_id
    return new_doc

def get_conversation(conversation_id: str, user_id: str = None, message_limit: int | None = None) -> dict:
    obj_id = _parse_object_id(conversation_id)
    if not obj_id:
        return None

    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id

    projection = {"messages": {"$slice": -message_limit}} if message_limit and message_limit > 0 else None
    doc = conversation_collection.find_one(query, projection)
    if doc:
        doc["_id"] = str(doc["_id"])
        doc["conversation_id"] = doc["_id"]
    return doc

def get_user_conversations(user_id: str) -> list:
    cursor = conversation_collection.find({"user_id": user_id}).sort("updated_at", -1)
    conversations = []
    for doc in cursor:
        doc_id = str(doc["_id"])
        conversations.append({
            "conversation_id": doc_id,
            "title": doc.get("title", "New Chat"),
            "updated_at": doc.get("updated_at"),
            "last_message": doc.get("last_message", "")
        })
    return conversations

def rename_conversation(conversation_id: str, new_title: str, user_id: str = None) -> dict:
    obj_id = _parse_object_id(conversation_id)
    if not obj_id:
        return None

    now = datetime.now(timezone.utc)
    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id

    update = {
        "$set": {
            "title": new_title,
            "updated_at": now
        }
    }

    conversation_collection.update_one(query, update)
    return get_conversation(conversation_id, user_id=user_id)

def delete_conversation(conversation_id: str, user_id: str = None) -> bool:
    obj_id = _parse_object_id(conversation_id)
    if not obj_id:
        return False

    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id

    result = conversation_collection.delete_one(query)
    return result.deleted_count > 0

def save_message(
    conversation_id: str,
    role: str,
    content: str,
    user_id: str = None,
    document: dict = None,
    generated_file: dict = None,
) -> bool:
    obj_id = _parse_object_id(conversation_id)
    if not obj_id:
        return False

    now = datetime.now(timezone.utc)
    message_item = {
        "role": role,
        "content": content,
        "timestamp": now
    }
    if document:
        message_item["document"] = document
    if generated_file:
        message_item["generated_file"] = generated_file

    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id

    update = {
        "$push": {"messages": message_item},
        "$set": {
            "updated_at": now,
            "last_message": content
        }
    }

    result = conversation_collection.update_one(query, update)
    return result.modified_count > 0

def edit_message(conversation_id: str, message_index: int, new_content: str, user_id: str = None) -> bool:
    obj_id = _parse_object_id(conversation_id)
    if not obj_id:
        return False

    now = datetime.now(timezone.utc)
    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id

    update = {
        "$set": {
            f"messages.{message_index}.content": new_content,
            "updated_at": now
        }
    }

    result = conversation_collection.update_one(query, update)
    return result.matched_count > 0

def truncate_conversation_messages(conversation_id: str, keep_count: int, user_id: str = None) -> bool:
    obj_id = _parse_object_id(conversation_id)
    if not obj_id:
        return False

    now = datetime.now(timezone.utc)
    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id

    doc = conversation_collection.find_one(query)
    if not doc:
        return False

    messages = doc.get("messages", [])
    truncated_messages = messages[:keep_count]
    last_msg = truncated_messages[-1]["content"] if truncated_messages else ""

    update = {
        "$set": {
            "messages": truncated_messages,
            "last_message": last_msg,
            "updated_at": now
        }
    }
    result = conversation_collection.update_one(query, update)
    return result.matched_count > 0


try:
    settings_collection.create_index("user_id", unique=True)
except Exception:
    pass

def get_default_settings(user_id: str) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "user_id": user_id,
        "appearance": {
            "theme": "dark",
            "accent_color": "#6366f1",
            "compact_mode": False
        },
        "ai": {
            "response_length": "balanced",
            "markdown_enabled": True,
            "personality": "default"
        },
        "memory": {
            "memory_enabled": True,
            "allow_long_term_memory": True
        },
        "system": {
            "created_at": now,
            "updated_at": now
        }
    }

def get_user_settings(user_id: str) -> dict:
    doc = settings_collection.find_one({"user_id": user_id})
    if not doc:
        default_doc = get_default_settings(user_id)
        try:
            settings_collection.insert_one(default_doc)
            doc = default_doc
        except Exception:
            doc = settings_collection.find_one({"user_id": user_id})
    
    if doc:
        if "_id" in doc:
            doc["_id"] = str(doc["_id"])
    return doc

def update_user_settings(user_id: str, updates: dict) -> dict:
    current = get_user_settings(user_id)
    if not current:
        return None
    
    now = datetime.now(timezone.utc)
    set_fields = {"system.updated_at": now}
    
    for section in ["appearance", "ai", "memory"]:
        if section in updates and isinstance(updates[section], dict):
            for key, val in updates[section].items():
                set_fields[f"{section}.{key}"] = val

    if set_fields:
        settings_collection.update_one({"user_id": user_id}, {"$set": set_fields})

    return get_user_settings(user_id)



def get_active_memories(user_id: str, category: str | None = None) -> list:
    """Return active memories for a user, sorted by newest.
    Optionally filter by a specific category.
    Embeddings are excluded for payload size.
    """
    filter_query = {"user_id": user_id, "active": True}
    if category:
        filter_query["category"] = category
    cursor = memory_collection.find(
        filter_query,
        {"embedding": 0}
    ).sort("created_at", -1)
    memories = []
    for doc in cursor:
        doc["memory_id"] = str(doc.pop("_id"))
        memories.append({
            "memory_id": doc["memory_id"],
            "category": doc.get("category"),
            "key": doc.get("key"),
            "memory": doc.get("memory"),
            "created_at": doc.get("created_at"),
            "updated_at": doc.get("updated_at")
        })
    return memories

def save_document(
    user_id: str,
    filename: str,
    mime_type: str,
    doc_type: str,
    content: str,
    raw_bytes: bytes | None = None,
    size_bytes: int | None = None,
    source_conversation_id: str | None = None,
) -> dict:
    now = datetime.now(timezone.utc)
    doc = {
        "user_id": user_id,
        "filename": filename,
        "mime_type": mime_type,
        "type": doc_type,
        "content": content,
        "created_at": now
    }
    if raw_bytes is not None and doc_type == "text":
        doc["raw_content"] = Binary(raw_bytes)
    if size_bytes is not None:
        doc["size_bytes"] = size_bytes
    if source_conversation_id:
        doc["source_conversation_id"] = source_conversation_id
    result = document_collection.insert_one(doc)
    doc["_id"] = str(result.inserted_id)
    doc["document_id"] = doc["_id"]
    return doc


def set_document_source_conversation_if_unset(
    document_id: str,
    conversation_id: str,
    user_id: str,
) -> bool:
    """Record the initial source conversation for an uploaded document if not already set."""
    obj_id = _parse_object_id(document_id)
    if not obj_id or not conversation_id or not user_id:
        return False
    result = document_collection.update_one(
        {
            "_id": obj_id,
            "user_id": user_id,
            "$or": [
                {"source_conversation_id": {"$exists": False}},
                {"source_conversation_id": None},
                {"source_conversation_id": ""},
            ],
        },
        {"$set": {"source_conversation_id": conversation_id}},
    )
    return result.modified_count > 0


def _compute_document_size_bytes(doc: dict) -> int:
    """Return stored size_bytes or derive an accurate fallback for legacy records."""
    stored = doc.get("size_bytes")
    if isinstance(stored, int) and stored >= 0:
        return stored

    raw_content = doc.get("raw_content")
    if raw_content is not None:
        return len(bytes(raw_content))

    content = doc.get("content")
    if doc.get("type") == "image" and isinstance(content, str) and content:
        # Estimate/decode exact original binary size from base64 string
        stripped = content.strip()
        padding = len(stripped) - len(stripped.rstrip("="))
        return max(0, (len(stripped) * 3) // 4 - padding)

    if isinstance(content, str):
        return len(content.encode("utf-8"))

    return 0


def get_document_conversation_map(user_id: str) -> tuple[dict[str, dict], dict[str, dict]]:
    """Return (conversations_by_id, doc_id_to_source_conversation) for a user."""
    cursor = conversation_collection.find(
        {"user_id": user_id},
        {
            "title": 1,
            "created_at": 1,
            "updated_at": 1,
            "active_document_id": 1,
            "messages.document.document_id": 1,
        },
    ).sort("created_at", 1)

    conversations_by_id: dict[str, dict] = {}
    doc_to_conv: dict[str, dict] = {}

    for conv in cursor:
        conv_id = str(conv["_id"])
        summary = {
            "conversation_id": conv_id,
            "title": conv.get("title") or "New Chat",
        }
        conversations_by_id[conv_id] = summary

        for msg in conv.get("messages") or []:
            msg_doc = msg.get("document") if isinstance(msg, dict) else None
            msg_doc_id = msg_doc.get("document_id") if isinstance(msg_doc, dict) else None
            if msg_doc_id and msg_doc_id not in doc_to_conv:
                doc_to_conv[str(msg_doc_id)] = summary

        active_doc_id = conv.get("active_document_id")
        if active_doc_id and str(active_doc_id) not in doc_to_conv:
            doc_to_conv[str(active_doc_id)] = summary

    return conversations_by_id, doc_to_conv


def resolve_document_source_conversation(
    doc: dict,
    user_id: str,
    conversations_by_id: dict[str, dict] | None = None,
    doc_to_conv: dict[str, dict] | None = None,
) -> dict | None:
    """Resolve {conversation_id, title} for an uploaded document if linked to an existing conversation."""
    if conversations_by_id is None or doc_to_conv is None:
        conversations_by_id, doc_to_conv = get_document_conversation_map(user_id)

    source_conv_id = doc.get("source_conversation_id")
    if source_conv_id and str(source_conv_id) in conversations_by_id:
        return conversations_by_id[str(source_conv_id)]

    doc_id = str(doc.get("document_id") or doc.get("_id") or "")
    if doc_id and doc_id in doc_to_conv:
        return doc_to_conv[doc_id]

    return None


def get_user_documents(user_id: str) -> list[dict]:
    """Return metadata for all uploaded documents belonging to user_id, newest first."""
    projection = {
        "_id": 1,
        "user_id": 1,
        "filename": 1,
        "mime_type": 1,
        "type": 1,
        "size_bytes": 1,
        "created_at": 1,
        "source_conversation_id": 1,
    }
    cursor = document_collection.find({"user_id": user_id}, projection).sort("created_at", -1)
    conversations_by_id, doc_to_conv = get_document_conversation_map(user_id)

    documents: list[dict] = []
    for doc in cursor:
        doc_id = str(doc["_id"])
        doc["_id"] = doc_id
        doc["document_id"] = doc_id

        if not isinstance(doc.get("size_bytes"), int):
            full_doc = document_collection.find_one(
                {"_id": _parse_object_id(doc_id), "user_id": user_id},
                {"type": 1, "size_bytes": 1, "raw_content": 1, "content": 1},
            )
            doc["size_bytes"] = _compute_document_size_bytes(full_doc or doc)

        doc["source_conversation"] = resolve_document_source_conversation(
            doc,
            user_id=user_id,
            conversations_by_id=conversations_by_id,
            doc_to_conv=doc_to_conv,
        )
        documents.append(doc)

    return documents


def delete_document(document_id: str, user_id: str) -> bool:
    """Delete an uploaded document owned by user_id and clear active conversation references."""
    obj_id = _parse_object_id(document_id)
    if not obj_id or not user_id:
        return False

    result = document_collection.delete_one({"_id": obj_id, "user_id": user_id})
    if result.deleted_count <= 0:
        return False

    conversation_collection.update_many(
        {"user_id": user_id, "active_document_id": document_id},
        {"$unset": {"active_document_id": ""}},
    )
    return True


def save_generated_file(
    user_id: str,
    filename: str,
    mime_type: str,
    file_type: str,
    content_bytes: bytes,
    source_document_id: str | None = None,
    preview_text: str | None = None,
) -> dict:
    """Persist a one-time generated/edited file outside the uploaded documents collection."""
    now = datetime.now(timezone.utc)
    doc = {
        "user_id": user_id,
        "filename": filename,
        "mime_type": mime_type,
        "type": file_type,
        "content": Binary(content_bytes),
        "size_bytes": len(content_bytes),
        "source_document_id": source_document_id,
        "preview_text": preview_text,
        "created_at": now,
    }
    result = generated_file_collection.insert_one(doc)
    file_id = str(result.inserted_id)
    return {
        "file_id": file_id,
        "filename": filename,
        "mime_type": mime_type,
        "type": file_type,
        "size_bytes": len(content_bytes),
        "preview_text": preview_text,
    }


def get_generated_file(file_id: str, user_id: str = None) -> dict | None:
    obj_id = _parse_object_id(file_id)
    if not obj_id:
        return None
    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id
    doc = generated_file_collection.find_one(query)
    if doc:
        doc["_id"] = str(doc["_id"])
        doc["file_id"] = doc["_id"]
    return doc

def get_document(document_id: str, user_id: str = None) -> dict:
    obj_id = _parse_object_id(document_id)
    if not obj_id:
        return None
    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id
    doc = document_collection.find_one(query)
    if doc:
        doc["_id"] = str(doc["_id"])
        doc["document_id"] = doc["_id"]
    return doc

def update_conversation_active_document(conversation_id: str, document_id: str, user_id: str = None) -> bool:
    obj_id = _parse_object_id(conversation_id)
    if not obj_id:
        return False
    query = {"_id": obj_id}
    if user_id:
        query["user_id"] = user_id
    update = {"$set": {"active_document_id": document_id, "updated_at": datetime.now(timezone.utc)}}
    result = conversation_collection.update_one(query, update)
    return result.modified_count > 0

