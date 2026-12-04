import json
from backend.core.groq_client import create_groq_client

client = create_groq_client()


def _format_recent_context(context: list | None) -> str:
    if not context:
        return ""
    lines = []
    for msg in context[-3:]:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
        text = str(content or "").strip()
        if text:
            if len(text) > 300:
                text = text[:300] + "..."
            lines.append(f"{role.capitalize()}: {text}")
    return "\n".join(lines)


def _parse_extracted_memories(raw_text: str) -> list[dict]:
    cleaned = (raw_text or "").strip().replace("```json", "").replace("```", "").strip()
    if not cleaned:
        return []
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return []

    if isinstance(parsed, dict):
        if isinstance(parsed.get("memories"), list):
            items = parsed["memories"]
        elif parsed.get("memory"):
            items = [parsed]
        else:
            items = []
    elif isinstance(parsed, list):
        items = parsed
    else:
        items = []

    valid = []
    for item in items[:3]:
        if isinstance(item, dict) and isinstance(item.get("memory"), str) and item["memory"].strip():
            valid.append(item)
    return valid


def extract_memory(user_message: str, context: list | None = None) -> list[dict]:
    context_block = _format_recent_context(context)
    user_payload = (
        f"Recent Context:\n{context_block}\n\nLatest User Message:\n{user_message}"
        if context_block
        else user_message
    )

    response = client.chat.completions.create(
        model="openai/gpt-oss-120b",
        messages=[
            {
                "role": "system",
                "content": """
You are a long-term memory extraction AI.

Extract ONLY durable, cross-conversation user information or standing behavioral instructions (max 3 items).

Allowed categories:
- instruction: Standing behavioral/formatting/teaching preferences for how Axiom should respond across future conversations (e.g., "Always use Python examples", "Keep responses concise", "Avoid emojis", "Explain step by step"). Extract these EVEN IF they appear inside a question or help request.
- preference: Durable likes, dislikes, tools, or favorites ("I prefer dark mode", "My favorite editor is Neovim").
- profession: Current job/role ("I work as...").
- past_profession: Former job/role ("I used to work as...").
- education: Current studies/learning ("I am studying...").
- goal: Long-term aspirations ("I want to become...").
- hobby: Ongoing hobbies/interests.
- skill: Known skills/technologies.
- personal: Durable personal facts (name, location, timezone, etc.).
- other: Other durable user facts.

CRITICAL — DO NOT SAVE:
- Temporary, one-off, or turn-scoped requests (e.g., "for this message only", "just this once", "summarize this in 2 lines", "right now", "give me an example for this error").
- Pure questions, math problems, greetings, thanks, or small talk with no durable user rule or fact.
- Unstated assumptions or inferences.

Resolve short follow-up confirmations (e.g., "Yes, always do that") using Recent Context if provided.

Return ONLY valid JSON:
{
  "memories": [
    {
      "memory": "concise normalized statement",
      "category": "instruction|preference|profession|education|goal|hobby|skill|personal|past_profession|other",
      "key": "short_snake_case_name",
      "memory_type": "single_value or multi_value",
      "confidence": 0.0-1.0
    }
  ]
}

If there are no durable memories to save, return:
{"memories": []}
""",
            },
            {
                "role": "user",
                "content": user_payload,
            },
        ],
        temperature=0,
        max_tokens=300,
    )

    result = response.choices[0].message.content or ""
    return _parse_extracted_memories(result)