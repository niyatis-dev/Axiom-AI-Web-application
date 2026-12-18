from groq import Groq
from dotenv import load_dotenv
from fastapi import HTTPException, status
import re
import base64
import logging

from backend.core.database import (
    get_conversation,
    save_message,
    create_conversation,
    rename_conversation,
    get_user_settings,
    get_active_memories,
    get_document,
    save_generated_file,
    update_conversation_active_document,
    set_document_source_conversation_if_unset,
)

from backend.core.memory import (
    normalize_key,
    save_memory,
    search_memories,
)
from backend.core.memory_extractor import extract_memory
from backend.core.agent_router import detect_tool, detect_tools
from backend.agents.calculator import calculate
from backend.agents.datetime_tool import (
    get_current_time,
    get_current_date,
    get_relative_date
)
from backend.agents.web_search import search_web
from backend.core.axiom_personality import AXIOM_PERSONALITY
from backend.core.document_processor import validate_image_content
from backend.core.document_editor import (
    has_edit_intent,
    has_explicit_document_reference,
    is_edit_candidate_text,
    process_document_edit_request,
)
from backend.core.groq_client import create_groq_client
from backend.core.verifier import verify_tool_result, reformulate_with_feedback

load_dotenv()

client = create_groq_client()

logger = logging.getLogger(__name__)

QWEN_IMAGE_MODEL = "qwen/qwen3.8-27b"
QWEN_MAX_COMPLETION_TOKENS = 700
IMAGE_UPSTREAM_ERROR_REPLY = (
    "I'm sorry, I couldn't analyze that image right now. Please try again."
)
IMAGE_EMPTY_RESPONSE_REPLY = (
    "I'm sorry, I couldn't generate an answer from that image. Please try again."
)
IMAGE_LENGTH_RESPONSE_REPLY = (
    "I'm sorry, the image response was cut off before it could be completed. Please try again with a more specific question."
)
IMAGE_INVALID_DOCUMENT_REPLY = (
    "I'm sorry, that image document could not be read. Please upload it again."
)
IMAGE_CONVERSATION_CONTINUITY_INSTRUCTION = (
    "This is the same active image document discussed in the prior conversation. "
    "Use the attached image together with the earlier messages to answer the follow-up. "
    "Carefully read visible text, screenshots, and tables in the image when they are relevant. "
    "Keep facts about the image consistent with prior answers unless the image provides "
    "clear contrary evidence; if correcting an earlier answer, explicitly explain why."
)
TEXT_DOCUMENT_GROUNDING_INSTRUCTION = (
    "The active document below is the source of truth for questions about it. "
    "Ground answers, calculations, filtering, and comparisons in its actual content. "
    "Do not invent values, rows, or facts; if the requested information is absent, say so clearly."
)


def _image_document_data_url(doc: dict) -> str:
    """Revalidate stored image content and build a canonical data URL.

    Revalidation also protects legacy records uploaded before MIME/signature
    validation was introduced.
    """
    try:
        raw_content = base64.b64decode(doc.get("content", ""), validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("Stored image content is not valid base64") from exc
    mime_type = validate_image_content(doc.get("filename", ""), raw_content)
    return f"data:{mime_type};base64,{doc['content']}"


def _attach_image_to_latest_user_message(prompt_messages: list[dict], data_url: str) -> None:
    for index in range(len(prompt_messages) - 1, -1, -1):
        if prompt_messages[index]["role"] == "user":
            original_text = prompt_messages[index]["content"]
            prompt_messages[index]["content"] = [
                {
                    "type": "text",
                    "text": f"{original_text}\n\n{IMAGE_CONVERSATION_CONTINUITY_INSTRUCTION}",
                },
                {"type": "image_url", "image_url": {"url": data_url}},
            ]
            return
    raise ValueError("Image request has no user message")


def _usage_summary(usage) -> dict:
    if usage is None:
        return {}
    return {
        name: getattr(usage, name, None)
        for name in ("prompt_tokens", "completion_tokens", "total_tokens")
        if getattr(usage, name, None) is not None
    }


def _qwen_image_completion(prompt_messages: list[dict]) -> str:
    """Call Qwen for an image turn and safely classify non-answer outcomes."""
    try:
        response = client.chat.completions.create(
            model=QWEN_IMAGE_MODEL,
            temperature=0.7,
            max_completion_tokens=QWEN_MAX_COMPLETION_TOKENS,
            reasoning_effort="none",
            reasoning_format="hidden",
            messages=prompt_messages,
        )
    except Exception as exc:
        logger.error(
            "[Document Agent] Qwen image request failed: exception_type=%s",
            type(exc).__name__,
        )
        return IMAGE_UPSTREAM_ERROR_REPLY

    choices = getattr(response, "choices", None) or []
    usage = _usage_summary(getattr(response, "usage", None))
    if not choices:
        logger.warning(
            "[Document Agent] Qwen image response had no choices: usage=%s",
            usage,
        )
        return IMAGE_EMPTY_RESPONSE_REPLY

    choice = choices[0]
    response_message = getattr(choice, "message", None)
    finish_reason = getattr(choice, "finish_reason", None)
    content = getattr(response_message, "content", None) if response_message else None
    refusal = getattr(response_message, "refusal", None) if response_message else None
    reasoning = getattr(response_message, "reasoning", None) if response_message else None
    logger.info(
        "[Document Agent] Qwen image response: finish_reason=%s content_length=%s refusal=%s reasoning_present=%s usage=%s",
        finish_reason,
        len(content) if isinstance(content, str) else None,
        bool(refusal),
        bool(reasoning),
        usage,
    )

    if isinstance(content, str) and content.strip():
        return content.strip()
    if finish_reason == "length":
        return IMAGE_LENGTH_RESPONSE_REPLY
    if refusal:
        return IMAGE_UPSTREAM_ERROR_REPLY
    return IMAGE_EMPTY_RESPONSE_REPLY


INSTRUCTION_MEMORY_TOKEN_BUDGET = 350
TOTAL_MEMORY_TOKEN_BUDGET = 700
SEMANTIC_MEMORY_LIMIT = 5
MIN_EXTRACTION_CONFIDENCE = 0.70
HISTORY_MESSAGE_WINDOW = 100
CHAT_INPUT_TOKEN_BUDGET = 12000
IMAGE_INPUT_TOKEN_BUDGET = 8000
MAX_TOOL_RESULT_TOKENS = 2500
MAX_TEXT_DOC_TOKENS = 4000
MESSAGE_OVERHEAD_TOKENS = 4


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return (len(text) + 3) // 4


def _truncate_to_token_budget(
    text: str,
    max_tokens: int,
    suffix: str = "\n\n[Truncated to fit context budget]",
) -> str:
    if not text or max_tokens <= 0:
        return ""
    if _estimate_tokens(text) <= max_tokens:
        return text
    max_chars = max(0, max_tokens * 4 - len(suffix))
    return text[:max_chars].rstrip() + suffix


def _pack_conversation_history(
    raw_messages: list,
    history_budget: int,
    max_messages: int = HISTORY_MESSAGE_WINDOW,
) -> list[dict]:
    """Pack up to `max_messages` recent turns contiguously within `history_budget`."""
    candidates = [
        {
            "role": m.get("role", "user"),
            "content": m.get("content")
            if isinstance(m.get("content"), str)
            else str(m.get("content") or ""),
        }
        for m in raw_messages[-max_messages:]
        if m.get("role") in ("user", "assistant", "system")
    ]
    if not candidates:
        return []

    latest = candidates[-1]
    packed_rev = [latest]
    used_tokens = _estimate_tokens(latest["content"]) + MESSAGE_OVERHEAD_TOKENS

    for msg in reversed(candidates[:-1]):
        msg_tokens = _estimate_tokens(msg["content"]) + MESSAGE_OVERHEAD_TOKENS
        if used_tokens + msg_tokens > history_budget:
            break
        packed_rev.append(msg)
        used_tokens += msg_tokens

    packed_rev.reverse()
    return packed_rev


def _is_context_length_error(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    message = str(exc).lower()
    if status_code == 413:
        return True
    keywords = ("context", "token", "length", "too large", "context_length_exceeded")
    if status_code == 400 and any(k in message for k in keywords):
        return True
    return any(k in message for k in ("context_length_exceeded", "request too large", "maximum context length"))


def _trim_prompt_for_fallback(prompt_messages: list[dict]) -> list[dict]:
    """Trim middle conversational history by half while preserving system messages and latest turn."""
    if len(prompt_messages) <= 2:
        return prompt_messages

    leading_system = [prompt_messages[0]] if prompt_messages[0].get("role") == "system" else []
    start_idx = len(leading_system)

    trailing_system = []
    end_idx = len(prompt_messages)
    while end_idx > start_idx and prompt_messages[end_idx - 1].get("role") == "system":
        trailing_system.insert(0, prompt_messages[end_idx - 1])
        end_idx -= 1

    history = prompt_messages[start_idx:end_idx]
    if len(history) <= 1:
        return prompt_messages

    keep_count = max(1, len(history) // 2)
    return leading_system + history[-keep_count:] + trailing_system


def _format_memory_line(memory: dict) -> str:
    return (
        f"- Category: {memory.get('category', 'other')}, "
        f"Key: {memory.get('key', '')}, "
        f"Value: {memory.get('memory', '')}\n"
    )


def _select_memories_within_budget(instructions: list, semantic_memories: list) -> list:
    """Combine standing behavioral instructions and semantic memories within token caps."""
    selected = []
    seen = set()
    instruction_tokens = 0
    total_tokens = 0

    for mem in instructions:
        value = (mem.get("memory") or "").strip()
        if not value:
            continue
        dedupe_key = (normalize_key(mem.get("key")), value.lower())
        if dedupe_key in seen or value.lower() in seen:
            continue
        cost = _estimate_tokens(_format_memory_line(mem))
        if instruction_tokens > 0 and instruction_tokens + cost > INSTRUCTION_MEMORY_TOKEN_BUDGET:
            continue
        if total_tokens + cost > TOTAL_MEMORY_TOKEN_BUDGET:
            continue
        seen.add(dedupe_key)
        seen.add(value.lower())
        selected.append(mem)
        instruction_tokens += cost
        total_tokens += cost

    for mem in semantic_memories:
        value = (mem.get("memory") or "").strip()
        if not value:
            continue
        dedupe_key = (normalize_key(mem.get("key")), value.lower())
        if dedupe_key in seen or value.lower() in seen:
            continue
        cost = _estimate_tokens(_format_memory_line(mem))
        if total_tokens + cost > TOTAL_MEMORY_TOKEN_BUDGET:
            break
        seen.add(dedupe_key)
        seen.add(value.lower())
        selected.append(mem)
        total_tokens += cost

    return selected


def _normalize_extracted_items(extracted) -> list[dict]:
    if not extracted:
        return []
    items = extracted if isinstance(extracted, list) else [extracted]
    qualified = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = (item.get("memory") or "").strip()
        if not text:
            continue
        try:
            confidence = float(item.get("confidence", 0.80))
        except (TypeError, ValueError):
            confidence = 0.80
        if confidence < MIN_EXTRACTION_CONFIDENCE:
            continue
        qualified.append(item)
    return qualified


def _extract_and_save_inline(
    user_id: str,
    user_input: str,
    recent_context: list | None = None,
) -> list[str]:
    extracted = (
        extract_memory(user_input, context=recent_context)
        if recent_context
        else extract_memory(user_input)
    )
    saved_ids = []
    for item in _normalize_extracted_items(extracted):
        saved_id = save_memory(user_id, item)
        if saved_id:
            saved_ids.append(saved_id)
    return saved_ids


def extract_and_save_memories(
    user_id: str,
    user_input: str,
    recent_context: list | None = None,
) -> list[str]:
    """Background-safe wrapper for post-turn memory extraction and persistence."""
    try:
        return _extract_and_save_inline(user_id, user_input, recent_context=recent_context)
    except Exception as exc:
        logger.warning(
            "[Memory] background extraction skipped: exception_type=%s (%s)",
            type(exc).__name__,
            exc,
        )
        return []


def _memory_enrichment(
    user_id: str,
    user_input: str,
    memory_enabled: bool,
    is_image_document: bool,
    allow_long_term_memory: bool = True,
    recent_context: list | None = None,
    defer_extraction: bool = False,
) -> list:
    """Extract (when inline and allowed) and retrieve standing instructions + relevant memories."""
    if not memory_enabled:
        return []

    def enrich() -> list:
        if allow_long_term_memory and not defer_extraction:
            _extract_and_save_inline(user_id, user_input, recent_context=recent_context)

        instructions = get_active_memories(user_id, category="instruction") or []

        semantic_memories = []
        try:
            semantic_memories = (
                search_memories(
                    user_id,
                    user_input,
                    category=None,
                    limit=SEMANTIC_MEMORY_LIMIT,
                )
                or []
            )
        except Exception as search_exc:
            logger.warning(
                "[Memory] semantic search skipped: exception_type=%s (%s)",
                type(search_exc).__name__,
                search_exc,
            )

        return _select_memories_within_budget(instructions, semantic_memories)

    try:
        return enrich()
    except Exception as exc:
        logger.warning(
            "[Memory] optional memory enrichment skipped: exception_type=%s (%s)",
            type(exc).__name__,
            exc,
        )
        return []


def _is_document_relevant(
    raw_messages: list,
    doc_filename: str | None = None,
    doc_type: str | None = None,
) -> bool:
    if len(raw_messages) <= 1:
        return True

    history = []
    for m in raw_messages[-4:]:
        content = m["content"]
        if isinstance(content, list):
            text_parts = [p["text"] for p in content if p.get("type") == "text"]
            content = " ".join(text_parts)
        history.append({"role": m["role"], "content": str(content)})

    doc_hint = (
        f"\nActive uploaded file in this conversation: {doc_filename} ({doc_type or 'file'})."
        if doc_filename
        else ""
    )

    try:
        response = client.chat.completions.create(
            model="openai/gpt-oss-20b",
            temperature=0.0,
            max_tokens=80,
            reasoning_effort="low",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are an AI assistant analyzing a conversation with an uploaded document/image."
                        f"{doc_hint}\n"
                        "Based on the conversation history, does the user's LATEST message refer to, "
                        "follow up on, ask to edit, or implicitly require the uploaded document/image to be answered?\n"
                        "Answer ONLY 'yes' or 'no'."
                    )
                },
                *history
            ]
        )
        answer = (response.choices[0].message.content or "").strip().lower()
        if not answer:
            return True
        if "no" in answer and "yes" not in answer:
            return False
        return True
    except Exception:
        return True


def _fallback_conversation_title(user_input: str) -> str:
    words = user_input.strip().split()
    return " ".join(words[:5]) if words else "New Chat"


def generate_conversation_title(user_input: str) -> str:
    try:
        response = client.chat.completions.create(
            model="openai/gpt-oss-20b",
            temperature=0.5,
            max_tokens=120,
            reasoning_effort="low",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Generate a short, relevant title for a conversation starting with the user message below.\n"
                        "Rules:\n"
                        "1. Maximum 5 words.\n"
                        "2. Never use quotation marks or quotes.\n"
                        "3. Do not include labels like 'Title:' or preamble.\n"
                        "4. Output ONLY the title text."
                    )
                },
                {
                    "role": "user",
                    "content": user_input
                }
            ]
        )

        raw_title = (response.choices[0].message.content or "").strip()
        clean_title = raw_title.replace('"', '').replace("'", "").replace('`', '').strip()
        words = clean_title.split()

        if len(words) > 5:
            clean_title = " ".join(words[:5])

        return clean_title if clean_title else _fallback_conversation_title(user_input)

    except Exception:
        return _fallback_conversation_title(user_input)

def _extract_calculator_expression(text: str) -> str:
    """
    Deterministically extract an arithmetic expression from a compound query
    when LLM reformulation fails.
    """
    if not text:
        return text

    # 1. Look for explicit calculation trigger words followed by a math expression
    patterns = [
        r'(?:calculate|compute|evaluate)\s+([0-9\.\s\+\-\*\/\(\)\%\^]+)',
        r'(?:what\s+is|what\'s)\s+([0-9\.\s\+\-\*\/\(\)\%\^]+)',
    ]
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE)
        if m:
            expr = m.group(1).strip(" \t\n\r.?!,;")
            if any(c.isdigit() for c in expr):
                return expr

    # 2. General arithmetic expression matching: numbers with math operators
    math_pattern = r'\(?\s*-?\d+(?:\.\d+)?\s*\)?(?:\s*[\+\-\*\/\%\^]+\s*\(?\s*-?\d+(?:\.\d+)?\s*\)?)+'
    m = re.search(math_pattern, text)
    if m:
        return m.group(0).strip(" \t\n\r.?!,;")

    return text

def _extract_search_query(text: str) -> str:
    """
    Deterministically extract the search-relevant clause from a compound query
    when LLM reformulation fails. Strips out time/date/calculator sub-clauses.
    """
    if not text:
        return text

    # Non-search clauses: time/date/calculator intent markers
    non_search_markers = [
        "what time", "current time", "time right now", "tell me the time",
        "what is the time", "whats the time", "what's the time",
        "today's date", "todays date", "what date", "what day", "current date",
        "tell me the date", "tell me today",
        "calculate ", "compute ", "evaluate ",
    ]

    # Split the compound query into clauses on common conjunctions/separators
    clauses = re.split(
        r',\s*and\s+|\s+and\s+also\s+|\s+and\s+tell\s+me\s+|\s+and\s+',
        text,
        flags=re.IGNORECASE,
    )

    if len(clauses) <= 1:
        return text

    # Find clauses that are NOT about other tools
    search_clauses = []
    for clause in clauses:
        clause_lower = clause.lower().strip()
        is_other_tool = False
        for marker in non_search_markers:
            if marker in clause_lower:
                is_other_tool = True
                break
        # Also check for bare math expressions
        if not is_other_tool and re.match(r'^[\d\s\+\-\*\/\%\^\(\)\.]+$', clause.strip()):
            is_other_tool = True
        if not is_other_tool and clause.strip():
            search_clauses.append(clause.strip())

    if search_clauses:
        result = " ".join(search_clauses)
        result = result.strip(" .,;!?")
        return result

    return text

def reformulate_query(user_input: str, tool: str, raw_messages: list, doc: dict = None) -> str:
    history = []
    for m in raw_messages[-6:]:
        content = m["content"]
        if isinstance(content, list):
            text_parts = [p["text"] for p in content if p.get("type") == "text"]
            content = " ".join(text_parts)
        history.append({"role": m["role"], "content": str(content)})

    doc_context = f"\nActive Document: {doc['filename']}" if doc else ""

    system_prompt = f"""You are a query reformulator for an AI assistant.
Your ONLY job is to reformulate the user's conversational request into a clean query string optimized for the '{tool}' tool.

Rules:
1. For calculator: extract only the math expression.
2. For search: create a concise search query. Resolve pronouns (it, that, this) using the conversation history. Preserve constraints like 'latest', 'official', 'news'.
3. For date/time: preserve the intended relative date/time question.
4. Output NOTHING EXCEPT the plain text query string. No JSON, no explanations, no formatting, no XML tags, no tool calls. Just the raw string to be passed to the tool.
5. If you cannot confidently resolve a pronoun, leave it ambiguous. Do NOT invent missing context."""

    prompt_content = f"Conversation History:\n{history}\n{doc_context}\nUser: {user_input}"
    
    try:
        response = client.chat.completions.create(
            model="openai/gpt-oss-20b",
            temperature=0.0,
            max_tokens=100,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt_content}
            ]
        )
        query = response.choices[0].message.content.strip()
        if query:
            return query
        if tool == "calculator":
            return _extract_calculator_expression(user_input)
        if tool == "search":
            return _extract_search_query(user_input)
        return user_input
    except Exception as e:
        logger.error(f"[Planner] Failed to reformulate query: {e}")
        if tool == "calculator":
            return _extract_calculator_expression(user_input)
        if tool == "search":
            return _extract_search_query(user_input)
        return user_input

def _run_multitool_pipeline(user_input: str, tools: list[str], raw_messages: list, doc: dict, timezone: str):
    results = []
    
    def _execute(t, q):
        if t == "calculator":
            return calculate(q)
        elif t == "time":
            return get_current_time(timezone)
        elif t == "date":
            msg = q.lower()
            if "tomorrow" in msg:
                return get_relative_date(1, timezone)
            elif "yesterday" in msg:
                return get_relative_date(-1, timezone)
            else:
                return get_current_date(timezone)
        elif t == "search":
            return search_web(q)
        return None

    for idx, tool in enumerate(tools[:2], 1):
        logger.info(f"[Orchestrator] Step {idx}: Running tool: {tool}")
        tool_query = reformulate_query(user_input, tool, raw_messages, doc=doc)
        logger.info(f"[Orchestrator] Tool '{tool}' reformulated query: {tool_query}")
        
        raw_result = _execute(tool, tool_query)
        verdict = verify_tool_result(user_input, tool, tool_query, raw_result, context=raw_messages, is_retry=False)
        logger.info(f"[Orchestrator] Tool '{tool}' verification verdict: {verdict['status']}")
        
        tool_result = None
        error = None
        
        if verdict["status"] == "retry":
            logger.info(f"[Verifier] Retrying {tool} query. Feedback: {verdict['feedback']}")
            retry_query = reformulate_with_feedback(user_input, tool, raw_messages, verdict["feedback"])
            logger.info(f"[Orchestrator] Tool '{tool}' retry query: {retry_query}")
            
            raw_retry_result = _execute(tool, retry_query)
            retry_verdict = verify_tool_result(user_input, tool, retry_query, raw_retry_result, context=raw_messages, is_retry=True)
            logger.info(f"[Orchestrator] Tool '{tool}' retry verification verdict: {retry_verdict['status']}")
            
            if retry_verdict["status"] == "valid":
                tool_result = retry_verdict["clean_result"]
                status = "valid"
            else:
                status = "failed"
                error = "Reliable tool evidence was unavailable after retry."
        elif verdict["status"] == "valid":
            tool_result = verdict["clean_result"]
            status = "valid"
        else:
            status = "failed"
            error = "Reliable tool evidence was unavailable."
            
        logger.info(f"[Orchestrator] Tool '{tool}' final status: {status}")
        results.append({
            "tool": tool.upper(),
            "status": status,
            "result": tool_result,
            "error": error
        })
        
    return results

# -----------------------
# Chat Loop
# -----------------------

def chat(
    user_id: str,
    conversation_id: str,
    message: str,
    timezone: str = None,
    document_id: str = None,
    background_tasks=None,
):

    user_input = message

    # Load conversation document by conversation_id
    conversation = None

    if conversation_id:
        conversation = get_conversation(
            conversation_id,
            user_id=user_id,
            message_limit=HISTORY_MESSAGE_WINDOW,
        )

    if not conversation:
        conversation = create_conversation(
            user_id,
            title="New Chat"
        )
        conversation_id = conversation["_id"]

    # Document Resolution
    doc = None
    if document_id:
        doc = get_document(document_id, user_id=user_id)
        if not doc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Referenced document not found",
            )

    active_document_id = document_id or (conversation.get("active_document_id") if conversation else None)

    if document_id and conversation:
        update_conversation_active_document(conversation_id, document_id, user_id)
        set_document_source_conversation_if_unset(document_id, conversation_id, user_id)
        active_document_id = document_id

    user_document = None
    if document_id and doc:
        user_document = {
            "document_id": str(doc["document_id"]),
            "filename": doc["filename"],
            "type": doc["type"],
            "mime_type": doc.get("mime_type", "")
            # NOTE: do NOT store base64 content here — it's fetched from
            # the documents collection at inference time via active_document_id.
        }

    # Append user message to conversation_id
    save_message(
        conversation_id,
        "user",
        user_input,
        user_id=user_id,
        document=user_document
    )

    # Get updated conversation history
    conversation = get_conversation(
        conversation_id,
        user_id=user_id,
        message_limit=HISTORY_MESSAGE_WINDOW,
    )

    raw_messages = conversation.get(
        "messages",
        []
    ) if conversation else []

    # Generate intelligent title on first user message if title is still default
    current_title = conversation.get(
        "title",
        "New Chat"
    ) if conversation else "New Chat"

    user_msg_count = sum(
        1
        for m in raw_messages
        if m.get("role") == "user"
    )

    if current_title in [
        "New Chat",
        "New Conversation",
        ""
    ] and user_msg_count <= 1:

        new_title = generate_conversation_title(
            user_input
        )

        rename_conversation(
            conversation_id,
            new_title,
            user_id=user_id
        )

        current_title = new_title

    # -----------------------
    # Retrieve AI Settings
    # -----------------------

    settings = get_user_settings(user_id) or {}
    ai_settings = settings.get("ai", {})
    memory_settings = settings.get("memory", {})

    response_length = ai_settings.get(
        "response_length",
        "balanced"
    )

    markdown_enabled = ai_settings.get(
        "markdown_enabled",
        True
    )

    personality = ai_settings.get(
        "personality",
        "adaptive"
    )

    memory_enabled = memory_settings.get(
        "memory_enabled",
        True
    )

    allow_long_term_memory = memory_settings.get(
        "allow_long_term_memory",
        True
    )

    settings_text = (
        f"- Response detail: {response_length}\n"
        f"- Markdown: {'enabled' if markdown_enabled else 'disabled'}\n"
        f"- Personality: {personality}"
    )

    # Memory enrichment remains unchanged for ordinary chat. For an image
    # turn it is optional context, so its failures must not prevent Qwen from
    # answering the image question.
    is_image_document = bool(doc and doc.get("type") == "image")
    recent_context = raw_messages[-4:-1] if len(raw_messages) > 1 else None
    memories = _memory_enrichment(
        user_id,
        user_input,
        memory_enabled,
        is_image_document,
        allow_long_term_memory=allow_long_term_memory,
        recent_context=recent_context,
        defer_extraction=background_tasks is not None,
    )

    instruction_text = ""
    memory_text = ""

    for memory in memories:
        line = _format_memory_line(memory)
        if memory.get("category") == "instruction":
            instruction_text += line
        else:
            memory_text += line

    if not instruction_text:
        instruction_text = "None\n"
    if not memory_text:
        memory_text = "None\n"

    # -----------------------
    # Build Prompt
    # -----------------------

    MASTER_PROMPT = f"""
        {AXIOM_PERSONALITY}

        ==================================================

        USER AI SETTINGS (RESPONSE STYLE PREFERENCES)

        These settings MUST take priority for response style.

        {settings_text}

        ==================================================

        PERSISTENT USER INSTRUCTIONS

        Follow these standing user preferences by default across
        conversations, unless the user explicitly overrides them
        in the current turn or they conflict with safety/system
        rules or the saved AI settings above.

        {instruction_text}
        ==================================================

        LONG-TERM MEMORY

        Use stored memories only when they genuinely improve
        the current response.

        Do not force memories into unrelated conversations.

        If the current conversation conflicts with stored
        memory, always trust the current conversation.

        Stored memories:

        {memory_text}

        ==================================================

        PROMPT PRIORITY

        1. Safety/system constraints and tool-grounding rules
        2. Explicit user request or temporary override in the current conversation
        3. User's saved AI settings (above)
        4. Persistent user instructions (above; newest wins if two conflict)
        5. Axiom's personality and relevant long-term memory
        6. General response-quality guidance

        ==================================================

        RESPONSE QUALITY

        Answer the user's question first.
        Then explain if needed.

        Maintain accuracy, relevance, and clarity.
        Provide appropriate detail as dictated by context and settings.
        Avoid unnecessary repetition.
        Avoid giant unreadable paragraphs.
        Make formatting contextual rather than rigid.

        ==================================================

        CAPABILITIES

        CRITICAL INSTRUCTION: DO NOT ATTEMPT TO CALL ANY TOOLS (e.g. web.run, search).
        You DO NOT have access to trigger tools yourself. 
        The system executes all required tools BEFORE you generate your response, and injects the results as text below. 
        Your ONLY job is to synthesize a natural language response using the provided text.

        If a previous response in this conversation was based on web search results,
        the sources (titles, URLs, dates) are visible in the conversation history.
        When the user asks about sources, refer to the actual sources cited in your
        previous response. Do NOT claim you cannot browse the web or access the internet.
        Do NOT invent sources that were not in your previous response.
        If the exact source details are no longer visible in the conversation history,
        say so honestly rather than fabricating them.

        """

    # -----------------------
    # Document Edit Gate (Phase 1)
    # -----------------------
    prechecked_relevance = None
    if active_document_id:
        direct_doc_cue = bool(
            document_id
            or is_edit_candidate_text(user_input or "")
            or has_explicit_document_reference(user_input or "")
        )
        prechecked_relevance = True if direct_doc_cue else _is_document_relevant(raw_messages)
        if prechecked_relevance:
            if not doc:
                doc = get_document(active_document_id, user_id=user_id)
            if doc and has_edit_intent(user_input, doc):
                edit_outcome = process_document_edit_request(user_input, doc, llm_client=client)
                if edit_outcome.get("handled"):
                    generated_file_meta = None
                    if edit_outcome.get("success") and edit_outcome.get("output"):
                        out = edit_outcome["output"]
                        generated_file_meta = save_generated_file(
                            user_id=user_id,
                            filename=out["filename"],
                            mime_type=out["mime_type"],
                            file_type=out["type"],
                            content_bytes=out["bytes"],
                            source_document_id=str(doc.get("document_id") or active_document_id),
                            preview_text=out.get("preview_text"),
                        )
                    ai_reply = edit_outcome["reply"]
                    save_message(
                        conversation_id,
                        "assistant",
                        ai_reply,
                        user_id=user_id,
                        generated_file=generated_file_meta,
                    )
                    if background_tasks is not None and memory_enabled and allow_long_term_memory:
                        background_tasks.add_task(
                            extract_and_save_memories,
                            user_id,
                            user_input,
                            recent_context,
                        )
                    response_payload = {
                        "response": ai_reply,
                        "conversation_id": conversation_id,
                        "title": current_title,
                    }
                    if generated_file_meta:
                        response_payload["generated_file"] = generated_file_meta
                    return response_payload
        else:
            doc = None

    tools = detect_tools(
        user_input,
        context=raw_messages
    )

    formatted_tool_result = None
    all_failed = False

    if tools:
        logger.info(f"[Orchestrator] Original user input: '{user_input}'")
        logger.info(f"[Orchestrator] Detected tools: {tools}")
        if len(tools) == 1:
            tool = tools[0]
            tool_query = reformulate_query(user_input, tool, raw_messages, doc=doc)
    
            def _execute(t, q):
                if t == "calculator":
                    return calculate(q)
                elif t == "time":
                    return get_current_time(timezone)
                elif t == "date":
                    msg = q.lower()
                    if "tomorrow" in msg:
                        return get_relative_date(1, timezone)
                    elif "yesterday" in msg:
                        return get_relative_date(-1, timezone)
                    else:
                        return get_current_date(timezone)
                elif t == "search":
                    return search_web(q)
                return None
    
            raw_result = _execute(tool, tool_query)
            verdict = verify_tool_result(user_input, tool, tool_query, raw_result, context=raw_messages, is_retry=False)
    
            if verdict["status"] == "retry":
                logger.info(f"[Verifier] Retrying {tool} query. Feedback: {verdict['feedback']}")
                retry_query = reformulate_with_feedback(user_input, tool, raw_messages, verdict["feedback"])
                
                raw_retry_result = _execute(tool, retry_query)
                retry_verdict = verify_tool_result(user_input, tool, retry_query, raw_retry_result, context=raw_messages, is_retry=True)
                
                if retry_verdict["status"] == "valid":
                    tool_result = retry_verdict["clean_result"]
                else:
                    tool_result = {"error": "Reliable tool evidence was unavailable after retry."}
            elif verdict["status"] == "valid":
                tool_result = verdict["clean_result"]
            else:
                tool_result = {"error": "Reliable tool evidence was unavailable."}
    
            if tool == "search":
                from urllib.parse import urlparse
    
                if tool_result and tool_result.get("error"):
                    formatted_tool_result = f"Search Error: {tool_result['error']}\n\nCRITICAL INSTRUCTION: Because the required tool evidence could not be verified, you MUST NOT answer the user's question using your internal training data. You MUST clearly state that reliable current evidence could not be found to answer the query. Do not invent or guess the answer."
                    all_failed = True
                elif tool_result:
                    results = tool_result.get("results", [])
                    def get_date(r):
                        d = r.get("published_date")
                        return d if d else ""
                    results.sort(key=get_date, reverse=True)
    
                    formatted_results = []
                    official_domains = ["python.org", "nextjs.org", "vercel.com", "mongodb.com", "oracle.com", "reactjs.org", "nodejs.org", "docker.com", "github.com", "microsoft.com", "apple.com"]
                    community_domains = ["reddit.com", "stackoverflow.com", "news.ycombinator.com", "twitter.com", "x.com", "youtube.com"]
    
                    for idx, r in enumerate(results, 1):
                        url = r.get("url", "")
                        try:
                            domain = urlparse(url).netloc.lower()
                            if domain.startswith("www."):
                                domain = domain[4:]
                        except:
                            domain = "unknown"
    
                        source_type = "Secondary/General"
                        if any(domain.endswith(d) or domain == d for d in official_domains):
                            source_type = "Official/Primary"
                        elif any(domain.endswith(d) or domain == d for d in community_domains):
                            source_type = "Community/Social"
                        elif "wikipedia.org" in domain:
                            source_type = "Secondary/Reference"
    
                        score = r.get("score", "N/A")
                        date_val = r.get("published_date") or "Unknown"
                        title = r.get("title", "")
                        snippet = r.get("content", "")
    
                        res_str = (
                            f"[RESULT {idx}]\n"
                            f"Score: {score}\n"
                            f"Date: {date_val}\n"
                            f"Domain: {domain} ({source_type})\n"
                            f"Title: {title}\n"
                            f"URL: {url}\n"
                            f"Snippet: {snippet}\n"
                        )
                        formatted_results.append(res_str)
    
                    formatted_tool_result = "\n".join(formatted_results)
            else:
                if isinstance(tool_result, dict) and tool_result.get("error"):
                    formatted_tool_result = f"Tool Error: {tool_result['error']}\n\nCRITICAL INSTRUCTION: Because the required tool evidence could not be verified, you MUST NOT answer the user's question using your internal training data. You MUST clearly state that reliable current evidence could not be found to answer the query. Do not invent or guess the answer."
                    all_failed = True
                else:
                    formatted_tool_result = str(tool_result)
        
        elif len(tools) == 2:
            from urllib.parse import urlparse
            multi_results = _run_multitool_pipeline(user_input, tools, raw_messages, doc, timezone)
            
            formatted_parts = []
            all_failed_check = True
            
            for res in multi_results:
                part = f"[TOOL {res['tool']}]\nStatus: {res['status']}\n"
                
                if res['status'] == 'failed':
                    part += f"Error:\n{res['error']}\n"
                else:
                    all_failed_check = False
                    if res['tool'] == 'SEARCH' and isinstance(res['result'], dict):
                        results_list = res['result'].get("results", [])
                        def get_date(r):
                            d = r.get("published_date")
                            return d if d else ""
                        results_list.sort(key=get_date, reverse=True)

                        formatted_results = []
                        official_domains = ["python.org", "nextjs.org", "vercel.com", "mongodb.com", "oracle.com", "reactjs.org", "nodejs.org", "docker.com", "github.com", "microsoft.com", "apple.com"]
                        community_domains = ["reddit.com", "stackoverflow.com", "news.ycombinator.com", "twitter.com", "x.com", "youtube.com"]

                        for idx, r in enumerate(results_list, 1):
                            url = r.get("url", "")
                            try:
                                domain = urlparse(url).netloc.lower()
                                if domain.startswith("www."):
                                    domain = domain[4:]
                            except:
                                domain = "unknown"

                            source_type = "Secondary/General"
                            if any(domain.endswith(d) or domain == d for d in official_domains):
                                source_type = "Official/Primary"
                            elif any(domain.endswith(d) or domain == d for d in community_domains):
                                source_type = "Community/Social"
                            elif "wikipedia.org" in domain:
                                source_type = "Secondary/Reference"

                            score = r.get("score", "N/A")
                            date_val = r.get("published_date") or "Unknown"
                            title = r.get("title", "")
                            snippet = r.get("content", "")

                            res_str = (
                                f"[RESULT {idx}]\n"
                                f"Score: {score}\n"
                                f"Date: {date_val}\n"
                                f"Domain: {domain} ({source_type})\n"
                                f"Title: {title}\n"
                                f"URL: {url}\n"
                                f"Snippet: {snippet}\n"
                            )
                            formatted_results.append(res_str)

                        part += "Result:\n" + "\n".join(formatted_results) + "\n"
                    else:
                        part += f"Result:\n{res['result']}\n"
                formatted_parts.append(part)
                
            formatted_tool_result = "\n".join(formatted_parts)
            all_failed = all_failed_check
            logger.info(f"[Orchestrator] Aggregate status - all_failed: {all_failed}")
            
            if all_failed:
                formatted_tool_result += "\n\nCRITICAL INSTRUCTION: Because all required tool evidence could not be verified, you MUST NOT answer the user's question using your internal training data. You MUST clearly state that reliable current evidence could not be found to answer the query. Do not invent or guess the answer."
            else:
                formatted_tool_result += "\n\nCRITICAL INSTRUCTION: If one or more tools failed, clearly state that the requested information for that part could not be found, and answer the rest using the successful tool results. You MUST use verified results only. Do not invent missing tool results or use your internal training data to fill in the missing parts."

    tool_system_message = None
    if formatted_tool_result:
        capped_tool_result = _truncate_to_token_budget(
            formatted_tool_result,
            MAX_TOOL_RESULT_TOKENS,
        )
        tool_system_message = {
            "role": "system",
            "content": f"""

                A tool has provided information.

                Use this information to answer the user naturally.

                Rules:
                - Do not mention tools.
                - Do not say "according to tool".
                - Do not recalculate (unless calculating a relative date/time based on the tool's provided current datetime).
                - Keep the response conversational.
                - CRITICAL: DO NOT use or attempt to call any external tools (like web.run or search). The search has already been executed. Just synthesize the answer from the text below.
                - For date/time, treat the tool's result as the absolute truth and never guess timezones from context.
                - For web search:
                  1. Cite only URLs that exist in the provided search results.
                  2. Never invent or reconstruct a URL.
                  3. Use the source whose content most directly supports the claim.
                  4. You MUST prioritize sources labeled (Official/Primary) over (Secondary/Reference) or (Community/Social) when they contain the required information. Do not cite Wikipedia or Reddit if an Official source is available for the same claim.
                  5. Do not cite a source merely because it contains the same keyword.
                  6. Do not use one source for unrelated claims when more appropriate sources are available.
                  7. For "latest", "newest", "this week", or "most recent" questions, use the actual available publication/release dates.
                  8. If the search results do not provide enough evidence, say so rather than guessing.
                  9. Preserve the actual title and URL returned by the search tool: [Title](URL).

                Tool result:

                {capped_tool_result}

                """
        }

    # -----------------------
    # Document Context
    # -----------------------
    # doc is already resolved above

    model_name = "openai/gpt-oss-120b"
    image_data_url = None
    text_document_message = None

    if active_document_id:
        if prechecked_relevance is not None:
            is_relevant = prechecked_relevance
        else:
            is_relevant = True
            if not document_id:
                is_relevant = _is_document_relevant(raw_messages)

        if is_relevant:
            if not doc:
                doc = get_document(active_document_id, user_id=user_id)
            if doc:
                if doc["type"] == "text":
                    capped_doc_content = _truncate_to_token_budget(
                        doc.get("content") or "",
                        MAX_TEXT_DOC_TOKENS,
                    )
                    text_document_message = {
                        "role": "system",
                        "content": (
                            f"ACTIVE DOCUMENT CONTEXT:\nFilename: {doc.get('filename')}\n"
                            f"{TEXT_DOCUMENT_GROUNDING_INSTRUCTION}\n\n"
                            f"Content:\n{capped_doc_content}"
                        )
                    }
                elif doc["type"] == "image":
                    model_name = QWEN_IMAGE_MODEL
                    try:
                        image_data_url = _image_document_data_url(doc)
                    except ValueError as exc:
                        logger.warning(
                            "[Document Agent] stored image validation failed: document_id=%s exception_type=%s",
                            doc.get("document_id"),
                            type(exc).__name__,
                        )
        else:
            doc = None

    # -----------------------
    # Token-Aware Context Packing
    # -----------------------
    input_budget = IMAGE_INPUT_TOKEN_BUDGET if model_name == QWEN_IMAGE_MODEL else CHAT_INPUT_TOKEN_BUDGET
    fixed_tokens = _estimate_tokens(MASTER_PROMPT) + MESSAGE_OVERHEAD_TOKENS
    if tool_system_message:
        fixed_tokens += _estimate_tokens(tool_system_message["content"]) + MESSAGE_OVERHEAD_TOKENS
    if text_document_message:
        fixed_tokens += _estimate_tokens(text_document_message["content"]) + MESSAGE_OVERHEAD_TOKENS
    if image_data_url:
        fixed_tokens += _estimate_tokens(IMAGE_CONVERSATION_CONTINUITY_INSTRUCTION) + MESSAGE_OVERHEAD_TOKENS

    history_budget = max(0, input_budget - fixed_tokens)
    formatted_history = _pack_conversation_history(
        raw_messages,
        history_budget=history_budget,
        max_messages=HISTORY_MESSAGE_WINDOW,
    )

    prompt_messages = [{"role": "system", "content": MASTER_PROMPT}]
    prompt_messages.extend(formatted_history)
    if tool_system_message:
        prompt_messages.append(tool_system_message)
    if text_document_message:
        prompt_messages.append(text_document_message)
    if image_data_url:
        _attach_image_to_latest_user_message(prompt_messages, image_data_url)

    logger.info(
        "[Context] packed %d/%d recent messages (fixed_tokens~%d, history_budget~%d)",
        len(formatted_history),
        min(len(raw_messages), HISTORY_MESSAGE_WINDOW),
        fixed_tokens,
        history_budget,
    )

    # -----------------------
    # Ask Groq
    # -----------------------

    if all_failed:
        ai_reply = "I couldn't find reliable up-to-date evidence to answer that accurately. Please try again or broaden the search."
        logger.info("[Chatbot] Skipping final LLM, returning deterministic failure.")
    elif model_name == QWEN_IMAGE_MODEL:
        ai_reply = (
            _qwen_image_completion(prompt_messages)
            if image_data_url
            else IMAGE_INVALID_DOCUMENT_REPLY
        )
    else:
        completion_kwargs = {
            "model": model_name,
            "temperature": 0.7,
            "max_tokens": 700,
            "messages": prompt_messages
        }
        ai_reply = None
        fallback_model = "openai/gpt-oss-20b"
        try:
            response = client.chat.completions.create(**completion_kwargs)
            ai_reply = response.choices[0].message.content
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            logger.error(
                f"[Chatbot] Groq chat completion failed on {model_name} "
                f"(type={type(exc).__name__}, status={status_code}): {exc}",
                exc_info=True
            )
            if model_name != fallback_model and status_code != 401:
                try:
                    logger.info(f"[Chatbot] Retrying chat completion with fallback model {fallback_model}")
                    fallback_messages = (
                        _trim_prompt_for_fallback(prompt_messages)
                        if _is_context_length_error(exc)
                        else prompt_messages
                    )
                    fallback_kwargs = {
                        **completion_kwargs,
                        "model": fallback_model,
                        "messages": fallback_messages,
                    }
                    response = client.chat.completions.create(**fallback_kwargs)
                    ai_reply = response.choices[0].message.content
                except Exception as fallback_exc:
                    logger.error(
                        f"[Chatbot] Fallback model {fallback_model} also failed "
                        f"(type={type(fallback_exc).__name__}, status={getattr(fallback_exc, 'status_code', None)}): {fallback_exc}",
                        exc_info=True
                    )
                    ai_reply = "I apologize, but I am currently unable to process your request due to an upstream service interruption. Please try again in a moment."
            else:
                ai_reply = "I apologize, but I am currently unable to process your request due to an upstream service interruption. Please try again in a moment."

        # Preserve existing non-image behavior.
        if not ai_reply:
            ai_reply = "I'm sorry, I wasn't able to generate a response. Please try again."

    # Save assistant reply
    save_message(
        conversation_id,
        "assistant",
        ai_reply,
        user_id=user_id
    )

    if background_tasks is not None and memory_enabled and allow_long_term_memory:
        background_tasks.add_task(
            extract_and_save_memories,
            user_id,
            user_input,
            recent_context,
        )

    return {
        "response": ai_reply,
        "conversation_id": conversation_id,
        "title": current_title
    }
