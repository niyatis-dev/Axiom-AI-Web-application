"""Basic document/image editing and capability validation for Axiom Document Agent (Phase 1).

Design constraints:
- Never mutates original uploaded documents in MongoDB.
- Validates every requested operation against actual format capabilities before execution.
- Produces at most one downloadable edited output per request in memory.
- Rejects unsupported operations with a natural, format-aware explanation.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
from io import BytesIO, StringIO
from typing import Any

from bs4 import BeautifulSoup
import docx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

try:
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from backend.core.document_processor import (
    IMAGE_MIME_BY_EXTENSION,
    MAX_IMAGE_BASE64_BYTES,
    MAX_IMAGE_PIXELS,
    SUPPORTED_IMAGE_EXTENSIONS,
    get_document_raw_bytes,
    get_extension,
)

logger = logging.getLogger(__name__)

MAX_GENERATED_FILE_BYTES = int(os.getenv("MAX_GENERATED_FILE_BYTES", 12 * 1024 * 1024))
MAX_AI_TEXT_EDIT_CHARS = int(os.getenv("MAX_AI_TEXT_EDIT_CHARS", 12_000))
MAX_PREVIEW_TEXT_CHARS = 4_000

TEXT_MIME_BY_EXTENSION = {
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
}

IMAGE_FORMAT_TO_PIL = {
    "png": ("PNG", ".png", "image/png"),
    "jpg": ("JPEG", ".jpg", "image/jpeg"),
    "jpeg": ("JPEG", ".jpeg", "image/jpeg"),
    "webp": ("WEBP", ".webp", "image/webp"),
}

IMAGE_SUPPORTED_OPS = {
    "crop",
    "resize",
    "rotate",
    "flip",
    "grayscale",
    "adjust",
    "blur",
    "watermark",
    "convert",
    "strip_metadata",
}

FORMAT_CAPABILITIES: dict[str, dict[str, Any]] = {
    ".png": {
        "label": "PNG image",
        "supported_ops": IMAGE_SUPPORTED_OPS,
        "summary": "crop, resize, rotate, flip, grayscale, brightness/contrast/sharpness/color adjustments, blur, simple text watermark, metadata removal, or format conversion (PNG/JPG/JPEG/WEBP)",
    },
    ".jpg": {
        "label": "JPG image",
        "supported_ops": IMAGE_SUPPORTED_OPS,
        "summary": "crop, resize, rotate, flip, grayscale, brightness/contrast/sharpness/color adjustments, blur, simple text watermark, metadata removal, or format conversion (PNG/JPG/JPEG/WEBP)",
    },
    ".jpeg": {
        "label": "JPEG image",
        "supported_ops": IMAGE_SUPPORTED_OPS,
        "summary": "crop, resize, rotate, flip, grayscale, brightness/contrast/sharpness/color adjustments, blur, simple text watermark, metadata removal, or format conversion (PNG/JPG/JPEG/WEBP)",
    },
    ".webp": {
        "label": "WEBP image",
        "supported_ops": IMAGE_SUPPORTED_OPS,
        "summary": "crop, resize, rotate, flip, grayscale, brightness/contrast/sharpness/color adjustments, blur, simple text watermark, metadata removal, or format conversion (PNG/JPG/JPEG/WEBP)",
    },
    ".txt": {
        "label": "TXT file",
        "supported_ops": {"replace_text", "append_text", "prepend_text", "filter_lines", "ai_edit"},
        "summary": "find-and-replace, appending/prepending text, filtering/removing lines, or rewriting/editing text content",
    },
    ".md": {
        "label": "Markdown file",
        "supported_ops": {"replace_text", "append_text", "prepend_text", "filter_lines", "ai_edit"},
        "summary": "find-and-replace, appending/prepending Markdown sections, filtering lines, or rewriting/formatting Markdown text",
    },
    ".json": {
        "label": "JSON file",
        "supported_ops": {"format_json", "set_key", "delete_key", "rename_key", "filter_items", "ai_edit"},
        "summary": "pretty-printing/minifying, sorting keys, setting/deleting/renaming keys, filtering JSON array items, or structured JSON edits",
    },
    ".csv": {
        "label": "CSV file",
        "supported_ops": {
            "filter_rows",
            "select_columns",
            "drop_columns",
            "rename_column",
            "sort_rows",
            "deduplicate",
            "trim_whitespace",
            "replace_value",
            "add_column",
        },
        "summary": "filtering rows, selecting/dropping/renaming/adding columns, sorting rows, deduplicating, trimming whitespace, or replacing cell values",
    },
    ".html": {
        "label": "HTML file",
        "supported_ops": {"replace_text", "update_title", "remove_elements", "set_text", "append_html", "prettify"},
        "summary": "replacing text inside tags, updating the page title, removing elements by tag/selector, updating element text, appending HTML snippets, or formatting HTML",
    },
    ".docx": {
        "label": "DOCX document",
        "supported_ops": {"replace_text", "append_paragraph", "remove_paragraph", "ai_rewrite_docx"},
        "summary": "find-and-replace across paragraphs and tables, appending paragraphs/headings, removing matching paragraphs, or generating a clean text-only rewritten DOCX",
    },
    ".pdf": {
        "label": "PDF document",
        "supported_ops": {"rotate_pages", "extract_pages", "delete_pages", "reorder_pages", "watermark", "redact_text", "create_edited_pdf"},
        "summary": "rotating pages, extracting/deleting/reordering pages, adding a text watermark, redacting matching text, or generating a new text-only PDF",
    },
}

# Explicit unsupported capability cues used both deterministically and in planner validation.
UNSUPPORTED_REQUEST_PATTERNS: list[tuple[str, str, set[str]]] = [
    (
        r"\b(remove|erase|delete|cut out)\b.{0,30}\b(background|person|people|object|watermark|logo|text in|text from|car|face|bystander|shadow)\b|\binpaint\b|\bgenerative fill\b|\bremove\s+the\s+\w+\s+from\s+(?:this|the)\s+(?:image|photo|picture)\b",
        "removing objects, people, or backgrounds from raster images",
        SUPPORTED_IMAGE_EXTENSIONS,
    ),
    (
        r"\b(upscale|super[- ]?resolution|enhance faces?|change (?:their|his|her|the) (?:clothes|shirt|hair|expression|style)|style transfer|turn into anime|make it photorealistic|add a (?:hat|dog|cat|car|person) to)\b",
        "generative image synthesis or AI restyling",
        SUPPORTED_IMAGE_EXTENSIONS,
    ),
    (
        r"\b(pivot\s+table|pivot\s+chart|chart|graph|sparkline|conditional formatting|cell color|bold header|excel formula|multi[- ]sheet|xlsx)\b",
        "creating charts, visual cell formatting, formulas, or multi-sheet Excel workbooks in plain CSV",
        {".csv"},
    ),
    (
        r"\b(keep(?:ing)?|preserv(?:e|ing)|retain(?:ing)?)\s+(?:the\s+)?(?:exact\s+)?(?:original\s+)?(?:layout|formatting|fonts?|columns|design)\b.{0,45}\b(rewrite|reformat|edit\s+paragraph|reflow|replace\s+paragraph)\b|\b(edit|rewrite|reflow)\b.{0,35}\b(in[- ]?place|preserving\s+(?:the\s+)?(?:exact\s+)?layout)\b",
        "layout-preserving in-place paragraph editing or text reflow inside an existing PDF",
        {".pdf"},
    ),
    (
        r"\b(fill(?:\s+out)?\s+(?:this\s+)?form|xfa|digital signature|sign\s+this\s+pdf|ocr\s+and\s+edit)\b",
        "PDF form filling, digital signing, or OCR layout reconstruction",
        {".pdf"},
    ),
    (
        r"\b(tracked changes|track changes|wordart|smartart|embedded chart)\b",
        "Word tracked changes, SmartArt, or embedded charts",
        {".docx"},
    ),
    (
        r"\b(execute|run)\s+(?:the\s+)?(?:javascript|script|js)\b|\bresponsive\s+css\s+redesign\b",
        "executing JavaScript or redesigning complex visual CSS layouts",
        {".html"},
    ),
]

EDIT_TRIGGER_VERBS = re.compile(
    r"\b("
    r"crop|resize|rescale|scale\s+down|scale\s+up|rotate|flip|mirror|grayscale|greyscale|"
    r"black\s+and\s+white|b&w|blur|brightness|contrast|sharpness|saturation|brighten|darken|sharpen|"
    r"watermark|stamp|"
    r"convert\s+(?:it|this|that|the\s+\w+)?\s*to|export\s+(?:it|this|that|as|to)|save\s+(?:it|this|that|as)|"
    r"minify|pretty[- ]?print|prettify|sort\s+keys|sort\s+rows|sort\s+by|deduplicate|"
    r"remove\s+duplicates?|drop\s+column|remove\s+column|rename\s+column|add\s+column|"
    r"select\s+column|keep\s+only\s+column|trim\s+whitespace|redact|"
    r"extract\s+page|delete\s+page|remove\s+page|reorder\s+page|reverse\s+page|"
    r"replac(?:e|ing)\s+.+?\s+with|find\s+and\s+replace|append|prepend|remove\s+(?:all\s+)?(?:blank|empty)\s+lines|"
    r"delete\s+key|remove\s+key|rename\s+key|set\s+key|update\s+title|remove\s+elements?|"
    r"(?:strip|remove)\s+(?:all\s+)?scripts?|strip\s+metadata|remove\s+metadata|"
    r"remove\s+(?:the\s+)?(?:background|person|object|watermark|logo)|inpaint|upscale|"
    r"edit\s+(?:it|this|that|(?:this|the)\s+(?:file|document|doc|image|photo|picture|pic|pdf|docx|html|csv|json|txt|text|md|markdown))|"
    r"modify\s+(?:it|this|that|(?:this|the)\s+(?:file|document|doc|image|photo|picture|pic|pdf|docx|html|csv|json|txt|text|md|markdown))|"
    r"update\s+(?:it|this|that|(?:this|the)\s+(?:file|document|doc|image|photo|picture|pic|pdf|docx|html|csv|json|txt|text|md|markdown))|"
    r"generate\s+(?:a|an)\s+(?:new|edited|updated)|create\s+(?:a|an)\s+(?:new|edited|updated)|"
    r"give\s+me\s+(?:a|an)\s+(?:new|edited|updated|downloadable)"
    r")\b",
    re.IGNORECASE,
)

NATURAL_EDIT_CUES = re.compile(
    r"(?:"
    r"^\s*(?:please\s+)?(?:edit|modify|update|change|rewrite|rephrase|reformat|fix|correct|clean(?:\s+up)?|add|insert|append|prepend|remove|delete|replace|swap|put|make\s+(?:it|this|that|the\s+\w+)|turn\s+(?:it|this|that|the\s+\w+))\b"
    r"|\b(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:edit|modify|update|change|rewrite|rephrase|reformat|fix|correct|clean(?:\s+up)?|add|insert|append|prepend|remove|delete|replace|swap|put|make|turn|convert|crop|resize|rotate|flip|blur|grayscale|watermark|redact|minify|prettify|sort|deduplicate|trim|extract|reorder)\b"
    r"|\b(?:do|would)\s+you\s+mind\s+(?:editing|modifying|updating|changing|rewriting|rephrasing|reformatting|fixing|correcting|cleaning(?:\s+up)?|adding|inserting|appending|prepending|removing|deleting|replacing|swapping|putting|making|turning|converting|cropping|resizing|rotating|flipping|blurring|watermarking|redacting|minifying|prettifying|sorting|deduplicating|trimming|extracting|reordering)\b"
    r"|\b(?:change|turn|switch|swap)\s+.+?\s+(?:to|into|for|with)\b"
    r"|\b(?:add|insert|put)\s+.+?\s+(?:at\s+the\s+(?:end|start|beginning|top|bottom)|after|before|to\s+(?:it|this|that|the\s+\w+)|into\s+(?:it|this|that|the\s+\w+))\b"
    r"|\b(?:remove|delete|drop|strip)\s+(?:the\s+|all\s+)?(?:first|last|line|lines|row|rows|paragraph|paragraphs|section|header|footer|comment|comments|column|columns|key|keys|element|elements|tag|tags|duplicate|duplicates|whitespace|blank|empty)\b"
    r"|\b(?:make\s+(?:it|this|that|the\s+\w+)|turn\s+(?:it|this|that|the\s+\w+))\s+(?:more\s+|less\s+)?(?:brighter|darker|sharper|blurrier|smaller|larger|bigger|cleaner|shorter|longer|concise|formal|casual|professional|clearer|simpler|grayscale|greyscale|black\s+and\s+white|b&w|square|horizontal|vertical|pretty|compact|minified)\b"
    r"|\bhow\s+(?:can|do)\s+(?:i|you)\s+edit\b"
    r")",
    re.IGNORECASE,
)

VAGUE_EDIT_ONLY_PATTERN = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+|help\s+me\s+|i\s+want\s+to\s+|how\s+(?:can|do)\s+(?:i|you)\s+)?(?:edit|modify|update|change)\s+(?:(?:this|the|that|my|a|an)\s+)?(?:it|this|that|file|document|doc|image|photo|picture|pic|pdf|docx|html|csv|json|txt|text|md|markdown)?\s*[?.!]*$",
    re.IGNORECASE,
)

EXPLICIT_DOCUMENT_REF_PATTERN = re.compile(
    r"\b(?:this|the|that|my|attached|uploaded|same|above)\s+"
    r"(?:file|document|doc|pdf|docx|image|photo|picture|pic|img|csv|json|html|txt|text|markdown|md|"
    r"table|spreadsheet|row|rows|column|columns|page|pages|paragraph|paragraphs|line|lines|section|sections)\b",
    re.IGNORECASE,
)

PURE_QUESTION_PREFIX = re.compile(
    r"^\s*(what|who|when|where|why|how\s+many|how\s+much|is|are|was|were|do|does|did|can\s+you\s+explain|explain|summarize|describe|list|tell\s+me\s+about)\b",
    re.IGNORECASE,
)

CONCEPTUAL_QA_PREFIX = re.compile(
    r"^\s*(?:can\s+you\s+explain|explain|describe|tell\s+me\s+about|what\s+is|what\s+are|why)\b",
    re.IGNORECASE,
)

EXPLICIT_FILE_OUTPUT_CUE = re.compile(
    r"\b(file|download|downloadable|export|save\s+(?:it|this|that)?\s*as|new\s+pdf|new\s+docx|new\s+image|updated\s+file|edited\s+file|convert\s+(?:it|this|that|the\s+\w+\s+)?to)\b",
    re.IGNORECASE,
)


def _passes_question_gate(text: str) -> bool:
    """Return True if text is NOT purely a Q&A query."""
    if not PURE_QUESTION_PREFIX.search(text):
        return True
    if EXPLICIT_FILE_OUTPUT_CUE.search(text):
        return True
    if CONCEPTUAL_QA_PREFIX.search(text):
        return False
    return bool(
        re.search(
            r"\b(crop(?:ping)?|resiz(?:e|ing)|rescal(?:e|ing)|rotat(?:e|ing)|flip(?:ping)?|mirror(?:ing)?|"
            r"blur(?:ring)?|grayscale|greyscale|redact(?:ing)?|minif(?:y|ying)|prettif(?:y|ying)|deduplicat(?:e|ing)|"
            r"watermark(?:ing)?|stamp(?:ing)?|convert(?:ing)?|replac(?:e|ing)|append(?:ing)?|prepend(?:ing)?|"
            r"brighten(?:ing)?|darken(?:ing)?|sharpen(?:ing)?|adjust(?:ing)?|"
            r"extract(?:ing)?\s+page|delet(?:e|ing)\s+page|remov(?:e|ing)\s+page|reorder(?:ing)?\s+page|revers(?:e|ing)\s+page|"
            r"drop(?:ping)?\s+column|renam(?:e|ing)\s+column|add(?:ing)?\s+column|remov(?:e|ing)\s+column|"
            r"delet(?:e|ing)\s+key|renam(?:e|ing)\s+key|set(?:ting)?\s+key|updat(?:e|ing)\s+title|trim(?:ming)?\s+whitespace)\b",
            text,
            re.IGNORECASE,
        )
    )


def has_explicit_document_reference(user_message: str, doc_filename: str | None = None) -> bool:
    """Return True when a follow-up message clearly references the active document or requests an edit."""
    if not user_message or not user_message.strip():
        return False
    text = user_message.strip()
    if doc_filename:
        base = os.path.basename(doc_filename).strip()
        stem, _ = os.path.splitext(base)
        lower = text.lower()
        if base and base.lower() in lower:
            return True
        if len(stem) >= 3 and re.search(rf"\b{re.escape(stem.lower())}\b", lower):
            return True
    if EXPLICIT_DOCUMENT_REF_PATTERN.search(text):
        return True
    if is_edit_candidate_text(text):
        return True
    return False


def is_edit_candidate_text(user_message: str) -> bool:
    """Fast text-only gate for candidate edit requests when an active document exists."""
    if not user_message:
        return False
    text = user_message.strip()
    if not text:
        return False

    for pattern, _, _ in UNSUPPORTED_REQUEST_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            return True

    if not _passes_question_gate(text):
        return False

    if EDIT_TRIGGER_VERBS.search(text) or NATURAL_EDIT_CUES.search(text):
        return True

    if EXPLICIT_FILE_OUTPUT_CUE.search(text) and re.search(
        r"\b(edit|modify|update|change|fix|rewrite|reformat|filter|sort|clean|format|crop|resize|rotate|convert|add|remove|delete|replace)\b",
        text,
        re.IGNORECASE,
    ):
        return True

    return False


def has_edit_intent(user_message: str, doc: dict | None) -> bool:
    """Fast deterministic gate to detect candidate file-edit requests without slowing Q&A."""
    if not user_message or not doc:
        return False
    text = user_message.strip()
    if not text:
        return False

    filename = doc.get("filename", "")
    ext = get_extension(filename)
    if ext not in FORMAT_CAPABILITIES:
        return False

    for pattern, _, target_exts in UNSUPPORTED_REQUEST_PATTERNS:
        if ext in target_exts and re.search(pattern, text, re.IGNORECASE):
            return True

    if not _passes_question_gate(text):
        return False

    if EDIT_TRIGGER_VERBS.search(text) or NATURAL_EDIT_CUES.search(text):
        return True

    base = os.path.basename(filename).strip()
    if base and re.search(rf"\b(?:edit|modify|update|change|rewrite|fix|clean(?:\s+up)?)\s+(?:the\s+|my\s+)?{re.escape(base)}\b", text, re.IGNORECASE):
        return True

    # Catch "filter ... into a new csv" or "rewrite ... as a downloadable txt"
    if EXPLICIT_FILE_OUTPUT_CUE.search(text) and re.search(
        r"\b(edit|modify|update|change|fix|rewrite|reformat|filter|sort|clean|format|crop|resize|rotate|convert|add|remove|delete|replace)\b",
        text,
        re.IGNORECASE,
    ):
        return True

    return False


def _sanitize_filename_stem(filename: str) -> str:
    stem, _ = os.path.splitext(os.path.basename(filename or "document"))
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    return cleaned or "document"


def _build_output_filename(original_filename: str, op_slug: str, target_ext: str) -> str:
    stem = _sanitize_filename_stem(original_filename)
    ext = target_ext if target_ext.startswith(".") else f".{target_ext}"
    ext = ext.lower()
    slug = re.sub(r"[^a-z0-9_-]+", "_", op_slug.lower()).strip("_") or "edited"
    if stem.lower().endswith(f"_{slug}"):
        return f"{stem}{ext}"
    return f"{stem}_{slug}{ext}"


def _unsupported_reply(ext: str, reason: str, doc_filename: str = "") -> str:
    cap = FORMAT_CAPABILITIES.get(ext)
    if not cap:
        return f"Editing isn't supported for '{doc_filename or ext}' files."
    return (
        f"I can {cap['summary']} for this {cap['label']}, "
        f"but {reason} isn't supported yet."
    )


def _clarify_reply(ext: str, doc_filename: str = "") -> str:
    cap = FORMAT_CAPABILITIES.get(ext)
    name_label = f"**{doc_filename}**" if doc_filename else "this file"
    if not cap:
        return f"Editing isn't supported for {name_label}."
    return (
        f"I can edit {name_label} right here and give you a downloadable updated copy (your original stays untouched). "
        f"Just tell me what change you want—for this {cap['label']}, I can {cap['summary']}."
    )


def _inspect_doc_metadata(doc: dict) -> dict[str, Any]:
    filename = doc.get("filename", "")
    ext = get_extension(filename)
    raw_bytes, is_exact = get_document_raw_bytes(doc)
    meta: dict[str, Any] = {
        "filename": filename,
        "ext": ext,
        "type": doc.get("type", ""),
        "has_exact_raw": is_exact,
        "raw_size": len(raw_bytes) if raw_bytes else 0,
    }
    if not raw_bytes:
        return meta

    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        try:
            with Image.open(BytesIO(raw_bytes)) as img:
                meta["width"], meta["height"] = img.size
                meta["mode"] = img.mode
        except Exception:
            pass
    elif ext == ".pdf" and is_exact:
        try:
            pdf = fitz.open(stream=raw_bytes, filetype="pdf")
            meta["page_count"] = len(pdf)
            pdf.close()
        except Exception:
            pass
    elif ext == ".csv":
        try:
            text = raw_bytes.decode("utf-8", errors="replace")
            reader = csv.reader(StringIO(text))
            headers = next(reader, None)
            if headers:
                meta["columns"] = headers
        except Exception:
            pass
    elif ext == ".docx" and is_exact:
        try:
            d = docx.Document(BytesIO(raw_bytes))
            meta["paragraph_count"] = len(d.paragraphs)
            meta["table_count"] = len(d.tables)
        except Exception:
            pass
    return meta


def _parse_page_numbers(spec: str, max_pages: int | None = None) -> list[int]:
    pages: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.match(r"^(\d+)\s*-\s*(\d+)$", part)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            step = 1 if start <= end else -1
            pages.extend(range(start, end + step, step))
        elif part.isdigit():
            pages.append(int(part))
    if max_pages is not None:
        return [p for p in pages if 1 <= p <= max_pages]
    return pages


def _deterministic_plan(user_message: str, doc: dict, meta: dict[str, Any]) -> dict[str, Any] | None:
    """Parse unambiguous single-intent or multi-step edit commands deterministically."""
    text = user_message.strip()
    lower = text.lower()
    ext = meta["ext"]

    for pattern, reason, target_exts in UNSUPPORTED_REQUEST_PATTERNS:
        if ext in target_exts and re.search(pattern, text, re.IGNORECASE):
            return {
                "is_edit_request": True,
                "operations": [{"op": "unsupported", "reason": reason}],
                "unsupported_reason": reason,
            }

    if VAGUE_EDIT_ONLY_PATTERN.match(text):
        return {
            "intent": "clarify",
            "is_edit_request": True,
            "needs_clarification": True,
            "clarification_prompt": _clarify_reply(ext, doc.get("filename", "")),
        }

    has_compound_clause = bool(
        re.search(r"(?:\b(?:and\s+then|then)\b|;)", lower)
        or (
            re.search(r"\band\b", lower)
            and not re.search(r"\b(?:find\s+and\s+replace|black\s+and\s+white|pretty\s+print\s+and\s+sort\s+keys)\b", lower)
        )
    )

    # --- Image deterministic rules ---
    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        ops: list[dict[str, Any]] = []
        ambiguous_partial = False

        # Aspect ratio crop (e.g., "crop to 1:1" / "crop to square")
        if re.search(r"\bcrop\b", lower):
            if "square" in lower or "1:1" in lower:
                ops.append({"op": "crop", "params": {"aspect_ratio": "1:1"}})
            elif m := re.search(r"\b(\d+)\s*:\s*(\d+)\b", lower):
                ops.append({"op": "crop", "params": {"aspect_ratio": f"{m.group(1)}:{m.group(2)}"}})
            elif m := re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:from\s+(?:all\s+)?(?:sides|edges))?", lower):
                ops.append({"op": "crop", "params": {"margin_pct": float(m.group(1))}})
            else:
                ambiguous_partial = True

        if re.search(r"\bresize\b|\bscale\b", lower):
            if m := re.search(r"\b(\d+)\s*[x×]\s*(\d+)\b", lower):
                ops.append({"op": "resize", "params": {"width": int(m.group(1)), "height": int(m.group(2))}})
            elif m := re.search(r"\b(\d+(?:\.\d+)?)\s*%\b", lower):
                ops.append({"op": "resize", "params": {"scale": float(m.group(1)) / 100.0}})
            elif m := re.search(r"\bwidth\s*(?:of|to|=)?\s*(\d+)\s*(?:px)?\b", lower):
                ops.append({"op": "resize", "params": {"width": int(m.group(1))}})
            elif m := re.search(r"\bheight\s*(?:of|to|=)?\s*(\d+)\s*(?:px)?\b", lower):
                ops.append({"op": "resize", "params": {"height": int(m.group(1))}})
            else:
                ambiguous_partial = True

        if re.search(r"\brotate\b", lower):
            if m := re.search(r"\brotate\b.{0,60}?(-?\d+(?:\.\d+)?)\s*(?:deg|degrees|°)?", lower):
                angle = float(m.group(1))
                if "counter" in lower or "anti" in lower or "left" in lower:
                    ops.append({"op": "rotate", "params": {"angle": angle, "clockwise": False}})
                else:
                    ops.append({"op": "rotate", "params": {"angle": angle, "clockwise": True}})
            else:
                ambiguous_partial = True

        if re.search(r"\bflip\b|\bmirror\b", lower):
            direction = "vertical" if re.search(r"\bvertical(?:ly)?|upside\s+down|top[- ]to[- ]bottom\b", lower) else "horizontal"
            ops.append({"op": "flip", "params": {"direction": direction}})

        if re.search(r"\bgrayscale\b|\bgreyscale\b|\bblack\s+and\s+white\b|\bb&w\b", lower):
            ops.append({"op": "grayscale", "params": {}})

        if re.search(r"\bblur\b", lower):
            m = re.search(r"\bblur\b.{0,20}?(\d+(?:\.\d+)?)", lower)
            radius = float(m.group(1)) if m else 3.0
            ops.append({"op": "blur", "params": {"radius": radius}})

        if re.search(r"\b(strip|remove)\s+(?:all\s+)?(?:exif|metadata)\b", lower):
            ops.append({"op": "strip_metadata", "params": {}})

        if m := re.search(r"\b(?:convert|save|export)\b.{0,25}?\bto\s+(png|jpg|jpeg|webp)\b", lower):
            ops.append({"op": "convert", "params": {"target_format": m.group(1)}})

        if (
            ops
            and not ambiguous_partial
            and not re.search(r"\b(brightness|brighten|darker|darken|contrast|sharpness|sharpen|saturation|color|watermark|text)\b", lower)
        ):
            return {"is_edit_request": True, "operations": ops}

    # --- JSON deterministic rules ---
    if ext == ".json" and not has_compound_clause:
        if re.search(r"\bminify\b|\bcompact\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "format_json", "params": {"mode": "minify", "sort_keys": "sort" in lower}}]}
        if re.search(r"\bpretty[- ]?print\b|\bprettify\b|\bformat\s+json\b|\bsort\s+keys\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "format_json", "params": {"mode": "pretty", "sort_keys": "sort" in lower}}]}

    # --- CSV deterministic rules ---
    if ext == ".csv" and not has_compound_clause:
        if re.search(r"\bdeduplicate\b|\bremove\s+duplicates?\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "deduplicate", "params": {}}]}
        if re.search(r"\btrim\s+whitespace\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "trim_whitespace", "params": {}}]}

    # --- Text / Markdown deterministic rules ---
    if ext in {".txt", ".md"} and not has_compound_clause:
        if m := re.match(r'^\s*(?:find\s+and\s+)?replace\s+["\'](.+?)["\']\s+with\s+["\'](.*?)["\']\s*(?:in\s+.*)?$', text, re.IGNORECASE):
            return {"is_edit_request": True, "operations": [{"op": "replace_text", "params": {"find": m.group(1), "replace": m.group(2)}}]}
        if re.search(r"\bremove\s+(?:all\s+)?blank\s+lines\b|\bremove\s+empty\s+lines\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "filter_lines", "params": {"mode": "remove_blank"}}]}

    # --- PDF deterministic rules ---
    if ext == ".pdf" and not has_compound_clause:
        if "rotate" in lower and (
            m := re.search(r"\brotate\b.*?(?:by\s+)?(-?\d+)\s*(?:deg|degrees|°)", lower)
            or re.search(r"\brotate\s+(-?\d+)\b", lower)
        ):
            angle = int(m.group(1))
            pages = None
            if pm := re.search(r"\bpages?\s+([\d,\s-]+)", lower):
                pages = _parse_page_numbers(pm.group(1))
            return {"is_edit_request": True, "operations": [{"op": "rotate_pages", "params": {"angle": angle, "pages": pages}}]}
        if m := re.search(r"\b(?:delete|remove)\s+pages?\s+([\d,\s-]+)", lower):
            pages = _parse_page_numbers(m.group(1))
            if pages:
                return {"is_edit_request": True, "operations": [{"op": "delete_pages", "params": {"pages": pages}}]}
        if m := re.search(r"\b(?:extract|keep)\s+(?:only\s+)?pages?\s+([\d,\s-]+)", lower):
            pages = _parse_page_numbers(m.group(1))
            if pages:
                return {"is_edit_request": True, "operations": [{"op": "extract_pages", "params": {"pages": pages}}]}
        if re.search(r"\breverse\s+(?:the\s+)?pages\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "reorder_pages", "params": {"order": "reverse"}}]}
        if m := re.match(r'^\s*redact\s+["\'](.+?)["\']', text, re.IGNORECASE):
            return {"is_edit_request": True, "operations": [{"op": "redact_text", "params": {"target": m.group(1)}}]}

    # --- HTML deterministic rules ---
    if ext == ".html" and not has_compound_clause:
        if re.search(r"\bprettify\b|\bformat\s+html\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "prettify", "params": {}}]}
        if re.search(r"\b(remove|strip)\s+(?:all\s+)?scripts?\b", lower):
            return {"is_edit_request": True, "operations": [{"op": "remove_elements", "params": {"selector": "script"}}]}

    # --- DOCX deterministic rules ---
    if ext == ".docx" and not has_compound_clause:
        if m := re.match(r'^\s*(?:find\s+and\s+)?replace\s+["\'](.+?)["\']\s+with\s+["\'](.*?)["\']\s*(?:in\s+.*)?$', text, re.IGNORECASE):
            return {"is_edit_request": True, "operations": [{"op": "replace_text", "params": {"find": m.group(1), "replace": m.group(2)}}]}

    return None


def _extract_json_object(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def plan_document_edit(user_message: str, doc: dict, llm_client=None) -> dict[str, Any]:
    """Plan a structured edit operation (or identify an unsupported request / Q&A query)."""
    meta = _inspect_doc_metadata(doc)
    det_plan = _deterministic_plan(user_message, doc, meta)
    if det_plan is not None:
        return det_plan

    if llm_client is None:
        return {
            "is_edit_request": True,
            "operations": [{"op": "unsupported", "reason": "interpreting that edit without a planner model"}],
            "unsupported_reason": "interpreting that edit",
        }

    ext = meta["ext"]
    cap = FORMAT_CAPABILITIES.get(ext, {})
    supported_ops = sorted(cap.get("supported_ops", set()))

    snippet = ""
    if doc.get("type") == "text":
        snippet = (doc.get("content") or "")[:1500]

    system_prompt = f"""You are Axiom's Document Edit Planner.
Given an active uploaded file and the user's message, output ONLY valid JSON (no markdown, no explanation).

First classify the user's intent:
1. `"qa"` (`"is_edit_request": false`): The user is only asking a question or asking to analyze/read/summarize the file (NOT asking you to produce an edited file).
2. `"clarify"` (`"is_edit_request": true, "needs_clarification": true`): The user wants to edit the file (or asks how they/you can edit it) without specifying what concrete change to make.
3. `"unsupported"` (`"is_edit_request": true`): The user asks for an operation NOT supported for {ext}.
4. `"edit"` (`"is_edit_request": true`): The user asks for one or more concrete supported edits to generate an updated file.

Active File Metadata:
{json.dumps(meta)}

Supported operations for {ext}: {supported_ops}
Operation schemas:
- Images (.png/.jpg/.jpeg/.webp):
  - {{"op": "crop", "params": {{"aspect_ratio": "1:1"}}}} OR {{"left_pct": 0, "top_pct": 0, "right_pct": 100, "bottom_pct": 100}} OR {{"margin_pct": 10}}
  - {{"op": "resize", "params": {{"width": int, "height": int}}}} OR {{"scale": float}}
  - {{"op": "rotate", "params": {{"angle": float, "clockwise": true}}}}
  - {{"op": "flip", "params": {{"direction": "horizontal"|"vertical"}}}}
  - {{"op": "grayscale", "params": {{}}}}
  - {{"op": "adjust", "params": {{"brightness": float, "contrast": float, "sharpness": float, "color": float}}}} (1.0 = unchanged)
  - {{"op": "blur", "params": {{"radius": float}}}}
  - {{"op": "watermark", "params": {{"text": str, "position": "bottom-right"|"bottom-left"|"top-left"|"top-right"|"center"}}}}
  - {{"op": "convert", "params": {{"target_format": "png"|"jpg"|"jpeg"|"webp"}}}}
  - {{"op": "strip_metadata", "params": {{}}}}
- TXT/MD (.txt/.md):
  - {{"op": "replace_text", "params": {{"find": str, "replace": str, "case_sensitive": true}}}}
  - {{"op": "append_text", "params": {{"text": str}}}}
  - {{"op": "prepend_text", "params": {{"text": str}}}}
  - {{"op": "filter_lines", "params": {{"mode": "remove_blank"|"keep_matching"|"remove_matching", "pattern": str}}}}
  - {{"op": "ai_edit", "params": {{"instruction": str}}}}
- JSON (.json):
  - {{"op": "format_json", "params": {{"mode": "pretty"|"minify", "sort_keys": bool}}}}
  - {{"op": "set_key", "params": {{"path": str, "value": any}}}}
  - {{"op": "delete_key", "params": {{"path": str}}}}
  - {{"op": "rename_key", "params": {{"old_key": str, "new_key": str}}}}
  - {{"op": "filter_items", "params": {{"field": str, "operator": "eq"|"neq"|"contains"|"gt"|"lt"|"gte"|"lte", "value": any}}}}
  - {{"op": "ai_edit", "params": {{"instruction": str}}}}
- CSV (.csv):
  - {{"op": "filter_rows", "params": {{"column": str, "operator": "eq"|"neq"|"contains"|"gt"|"lt"|"gte"|"lte", "value": str}}}}
  - {{"op": "select_columns", "params": {{"columns": [str]}}}}
  - {{"op": "drop_columns", "params": {{"columns": [str]}}}}
  - {{"op": "rename_column", "params": {{"old_name": str, "new_name": str}}}}
  - {{"op": "sort_rows", "params": {{"column": str, "descending": false}}}}
  - {{"op": "deduplicate", "params": {{"column": str|null}}}}
  - {{"op": "trim_whitespace", "params": {{}}}}
  - {{"op": "replace_value", "params": {{"find": str, "replace": str, "column": str|null}}}}
  - {{"op": "add_column", "params": {{"name": str, "value": str}}}}
- HTML (.html):
  - {{"op": "replace_text", "params": {{"find": str, "replace": str}}}}
  - {{"op": "update_title", "params": {{"title": str}}}}
  - {{"op": "remove_elements", "params": {{"selector": str}}}}
  - {{"op": "set_text", "params": {{"selector": str, "text": str}}}}
  - {{"op": "append_html", "params": {{"html": str}}}}
  - {{"op": "prettify", "params": {{}}}}
- DOCX (.docx):
  - {{"op": "replace_text", "params": {{"find": str, "replace": str}}}}
  - {{"op": "append_paragraph", "params": {{"text": str, "heading": false}}}}
  - {{"op": "remove_paragraph", "params": {{"contains": str}}}}
  - {{"op": "ai_rewrite_docx", "params": {{"instruction": str}}}} (ONLY for explicit content rewrite/cleanup where user does not require preserving complex formatting)
- PDF (.pdf):
  - {{"op": "rotate_pages", "params": {{"angle": 90|180|270, "pages": [int]|null}}}}
  - {{"op": "extract_pages", "params": {{"pages": [int]}}}}
  - {{"op": "delete_pages", "params": {{"pages": [int]}}}}
  - {{"op": "reorder_pages", "params": {{"order": "reverse"|[int]}}}}
  - {{"op": "watermark", "params": {{"text": str}}}}
  - {{"op": "redact_text", "params": {{"target": str}}}}
  - {{"op": "create_edited_pdf", "params": {{"instruction": str}}}} (ONLY when creating a new text-only PDF is acceptable; if user asks to edit/reflow layout of an existing formatted PDF in-place, mark unsupported!)

If the request asks to edit the file without specifying what change to apply (e.g., "edit this file", "can you edit it?", "how can I edit this?"), return:
{{"intent": "clarify", "is_edit_request": true, "needs_clarification": true}}

If the request asks for something NOT supported by {ext} (e.g., object removal, background removal, generative fill, Excel charts, PDF layout-preserving paragraph reflow, tracked changes), return:
{{"intent": "unsupported", "is_edit_request": true, "operations": [{{"op": "unsupported", "reason": "<concise description of the unsupported capability>"}}], "unsupported_reason": "<concise description>"}}

If the request is purely Q&A/analysis, return:
{{"intent": "qa", "is_edit_request": false}}

Otherwise return:
{{"intent": "edit", "is_edit_request": true, "operations": [...]}}"""

    user_prompt = f"User Message: {user_message}"
    if snippet:
        user_prompt += f"\n\nDocument Preview:\n{snippet}"

    try:
        response = llm_client.chat.completions.create(
            model="openai/gpt-oss-20b",
            temperature=0.0,
            max_tokens=800,
            reasoning_effort="low",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        )
        raw_content = response.choices[0].message.content or ""
        parsed = _extract_json_object(raw_content)
        if not parsed:
            logger.warning("[Document Editor] planner returned unparseable output (len=%d)", len(raw_content))
            return {"intent": "error", "is_edit_request": True, "planner_error": True}
        return parsed
    except Exception as exc:
        logger.warning("[Document Editor] planner call failed: %s", type(exc).__name__)
        return {"intent": "error", "is_edit_request": True, "planner_error": True}


def _to_float(value: Any) -> float | None:
    try:
        if isinstance(value, bool) or value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int | None:
    try:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, float) and not value.is_integer():
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def validate_edit_plan(plan: dict[str, Any], doc: dict) -> tuple[bool, str | None]:
    """Validate planned operations against the file format's real capabilities before execution."""
    if not plan or not plan.get("is_edit_request"):
        return False, None

    filename = doc.get("filename", "")
    ext = get_extension(filename)
    cap = FORMAT_CAPABILITIES.get(ext)
    if not cap:
        return False, f"Editing isn't supported for '{filename or 'this file'}'."

    raw_bytes, is_exact = get_document_raw_bytes(doc)
    if not raw_bytes:
        return False, "I couldn't read the original file data needed to perform that edit. Please upload the file again."

    operations = plan.get("operations") or []
    if not isinstance(operations, list) or not operations:
        return False, _unsupported_reply(ext, "that edit request", filename)

    supported_ops: set[str] = cap["supported_ops"]
    meta = _inspect_doc_metadata(doc)
    csv_columns = list(meta.get("columns") or [])
    json_data: Any = None
    if ext == ".json":
        try:
            json_data = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            return False, "This JSON file does not contain valid JSON, so structured JSON edits cannot be applied."

    for step in operations:
        if not isinstance(step, dict):
            return False, _unsupported_reply(ext, "that operation", filename)
        op = step.get("op")
        params = step.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if op == "unsupported":
            reason = step.get("reason") or plan.get("unsupported_reason") or "that operation"
            return False, _unsupported_reply(ext, reason, filename)

        if op not in supported_ops:
            return False, _unsupported_reply(ext, f"'{op}'", filename)

        # Format-specific parameter & prerequisite checks
        if ext in SUPPORTED_IMAGE_EXTENSIONS:
            if op == "convert":
                fmt = str(params.get("target_format", "")).lower().lstrip(".")
                if fmt not in IMAGE_FORMAT_TO_PIL:
                    return False, _unsupported_reply(ext, f"converting images to '{fmt or 'that format'}'", filename)
            elif op == "crop":
                has_ratio = bool(params.get("aspect_ratio"))
                has_margin = params.get("margin_pct") is not None
                has_box = all(k in params for k in ("left_pct", "top_pct", "right_pct", "bottom_pct"))
                if not (has_ratio or has_margin or has_box):
                    return False, "Please specify how you'd like the image cropped (for example, '1:1 square', '16:9', or '10% from the edges')."
                if has_ratio:
                    m = re.match(r"^\s*(\d+)\s*:\s*(\d+)\s*$", str(params["aspect_ratio"]))
                    if not m or int(m.group(1)) <= 0 or int(m.group(2)) <= 0:
                        return False, "Crop aspect ratio must be two positive integers like '1:1' or '16:9'."
                if has_margin:
                    margin = _to_float(params["margin_pct"])
                    if margin is None or margin <= 0 or margin >= 49:
                        return False, "Crop margin percentage must be between 1% and 48%."
                if has_box:
                    coords = [_to_float(params[k]) for k in ("left_pct", "top_pct", "right_pct", "bottom_pct")]
                    if any(c is None for c in coords):
                        return False, "Crop coordinates must be numeric percentages between 0 and 100."
                    l, t, r, b = coords  # type: ignore[misc]
                    if not (0 <= l < r <= 100 and 0 <= t < b <= 100):
                        return False, "Crop coordinates must be valid percentages with left < right and top < bottom between 0 and 100."
            elif op == "resize":
                scale = params.get("scale")
                w = params.get("width")
                h = params.get("height")
                if scale is None and w is None and h is None:
                    return False, "Please specify target dimensions (like 800x600) or a scale percentage (like 50%)."
                if scale is not None:
                    scale_val = _to_float(scale)
                    if scale_val is None or scale_val <= 0 or scale_val > 10:
                        return False, "Resize scale must be greater than 0% and at most 1000%."
                if w is not None:
                    w_val = _to_int(w)
                    if w_val is None or w_val <= 0:
                        return False, "Resize width must be a positive integer pixel value."
                if h is not None:
                    h_val = _to_int(h)
                    if h_val is None or h_val <= 0:
                        return False, "Resize height must be a positive integer pixel value."
            elif op == "rotate" and params.get("angle") is not None and _to_float(params.get("angle")) is None:
                return False, "Rotate angle must be a number in degrees."
            elif op == "blur" and params.get("radius") is not None and _to_float(params.get("radius")) is None:
                return False, "Blur radius must be a numeric value."
            elif op == "watermark" and not str(params.get("text", "")).strip():
                return False, "Please provide the watermark text to add to the image."

        elif ext == ".pdf":
            if op in {"rotate_pages", "extract_pages", "delete_pages", "reorder_pages", "watermark", "redact_text"} and not is_exact:
                return False, (
                    "This PDF was uploaded before original-file preservation was enabled, so page-level PDF editing "
                    "isn't available on this copy. Please re-upload the PDF to rotate, extract, delete, watermark, or redact pages."
                )
            page_count = meta.get("page_count")
            if op == "rotate_pages":
                angle = _to_int(params.get("angle", 90))
                if angle is None or angle % 90 != 0:
                    return False, "PDF pages can only be rotated in multiples of 90 degrees (90, 180, or 270)."
                pages = params.get("pages")
                if pages is not None:
                    if not isinstance(pages, list) or any(_to_int(p) is None for p in pages):
                        return False, "PDF page numbers must be integers."
                    if pages and page_count and not any(1 <= int(p) <= page_count for p in pages):
                        return False, f"Requested page numbers are outside this PDF's range (1–{page_count})."
            elif op in {"extract_pages", "delete_pages"}:
                pages = params.get("pages") or []
                if not isinstance(pages, list) or not pages:
                    return False, "Please specify which page numbers to keep or remove."
                parsed_pages = [_to_int(p) for p in pages]
                if any(p is None for p in parsed_pages):
                    return False, "PDF page numbers must be integers."
                if page_count:
                    valid_pages = [p for p in parsed_pages if p is not None and 1 <= p <= page_count]
                    if not valid_pages:
                        return False, f"Requested page numbers are outside this PDF's range (1–{page_count})."
                    if op == "delete_pages" and len(set(valid_pages)) >= page_count:
                        return False, "You can't delete every page from the PDF—at least one page must remain."
            elif op == "redact_text" and not str(params.get("target", "")).strip():
                return False, "Please provide the exact text you want redacted from the PDF."
            elif op == "watermark" and not str(params.get("text", "")).strip():
                return False, "Please provide the watermark text to stamp onto the PDF."
            elif op == "create_edited_pdf":
                if len(operations) > 1:
                    return False, "Creating a new text-only PDF cannot be combined with in-place page operations in one pass."
                text_len = len(doc.get("content") or "")
                if text_len > MAX_AI_TEXT_EDIT_CHARS:
                    return False, (
                        f"This PDF's extracted text ({text_len:,} characters) is too long for a single-pass text rewrite. "
                        f"I can still {cap['summary']}."
                    )

        elif ext == ".docx":
            if op in {"replace_text", "append_paragraph", "remove_paragraph"} and not is_exact:
                return False, (
                    "This DOCX was uploaded before original-file preservation was enabled. "
                    "Please re-upload the DOCX so I can edit it without discarding tables and styles."
                )
            if op == "replace_text" and not str(params.get("find", "")):
                return False, "Please specify the text to find and replace."
            if op == "append_paragraph" and not str(params.get("text", "")).strip():
                return False, "Please provide the paragraph text to append."
            if op == "remove_paragraph" and not str(params.get("contains", "")).strip():
                return False, "Please specify which matching paragraph text to remove."
            if op == "ai_rewrite_docx":
                if len(operations) > 1:
                    return False, "Full DOCX rewrite cannot be combined with targeted paragraph edits in one pass."
                if len(doc.get("content") or "") > MAX_AI_TEXT_EDIT_CHARS:
                    return False, "This DOCX is too large for a full single-pass rewrite. Try targeted find-and-replace or appending text instead."

        elif ext == ".html":
            if not is_exact:
                return False, (
                    "This HTML file was uploaded before original-file preservation was enabled. "
                    "Please re-upload the HTML file so its tags and structure can be edited."
                )
            if op == "replace_text" and not str(params.get("find", "")):
                return False, "Please specify the text to find and replace."
            if op in {"remove_elements", "set_text"} and not str(params.get("selector", "")).strip():
                return False, "Please provide a tag or CSS selector for the HTML element."

        elif ext == ".csv":
            col = params.get("column") or params.get("old_name")
            if op in {"filter_rows", "sort_rows", "rename_column"} and not col:
                return False, f"Please specify a column name{f' (available: {', '.join(csv_columns)})' if csv_columns else ''}."
            if op in {"filter_rows", "sort_rows", "rename_column"} and csv_columns and col not in csv_columns:
                return False, f"Column '{col}' was not found in {filename}. Available columns: {', '.join(csv_columns)}."
            if op in {"deduplicate", "replace_value"} and params.get("column") and csv_columns and params["column"] not in csv_columns:
                return False, f"Column '{params['column']}' was not found in {filename}. Available columns: {', '.join(csv_columns)}."
            if op == "rename_column":
                new_name = str(params.get("new_name", "")).strip()
                if not new_name:
                    return False, "Please specify the new column name."
                if csv_columns and col in csv_columns:
                    csv_columns[csv_columns.index(col)] = new_name
            elif op == "add_column":
                new_col = str(params.get("name", "")).strip()
                if not new_col:
                    return False, "Please specify a name for the new CSV column."
                if csv_columns:
                    csv_columns.append(new_col)
            elif op in {"select_columns", "drop_columns"}:
                req_cols = params.get("columns") or []
                if not isinstance(req_cols, list) or not req_cols:
                    return False, "Please specify one or more column names."
                if csv_columns:
                    missing = [c for c in req_cols if c not in csv_columns]
                    if missing:
                        return False, f"Column(s) {', '.join(missing)} not found. Available columns: {', '.join(csv_columns)}."
                    if op == "drop_columns":
                        if len(set(req_cols)) >= len(csv_columns):
                            return False, "You can't drop every column from the CSV."
                        csv_columns = [c for c in csv_columns if c not in set(req_cols)]
                    else:
                        csv_columns = list(req_cols)
            elif op == "trim_whitespace" and csv_columns:
                csv_columns = [c.strip() for c in csv_columns]

        elif ext == ".json":
            if op in {"set_key", "delete_key"} and not str(params.get("path", "")).strip():
                return False, f"Please specify the JSON key path for '{op}'."
            if op == "rename_key" and (not str(params.get("old_key", "")).strip() or not str(params.get("new_key", "")).strip()):
                return False, "Please specify both the old key name and the new key name."
            if op == "filter_items":
                if not isinstance(json_data, list):
                    return False, "Filtering items requires the JSON file's top-level value to be an array."
                if not str(params.get("field", "")).strip():
                    return False, "Please specify which field to filter the JSON array by."
            if op == "ai_edit" and len(raw_bytes) > MAX_AI_TEXT_EDIT_CHARS:
                return False, "This JSON file is too large for a single-pass AI edit. Try key-level updates, filtering, formatting, or sorting instead."

        elif ext in {".txt", ".md"}:
            if op == "replace_text" and not str(params.get("find", "")):
                return False, "Please specify the text to find and replace."
            if op == "ai_edit" and len(raw_bytes) > MAX_AI_TEXT_EDIT_CHARS:
                return False, "This text file is too large for a full single-pass AI rewrite. Try find-and-replace, line filtering, or appending text instead."

    return True, None


def _run_llm_text_transform(instruction: str, source_text: str, target_desc: str, llm_client) -> str:
    if llm_client is None:
        raise RuntimeError("LLM client unavailable for text transformation")
    response = llm_client.chat.completions.create(
        model="openai/gpt-oss-120b",
        temperature=0.2,
        max_tokens=4000,
        messages=[
            {
                "role": "system",
                "content": (
                    f"You are editing a {target_desc}. Apply ONLY the requested edit faithfully to the source content.\n"
                    "Output ONLY the complete edited file content with no preamble, no explanation, and no wrapping code fences unless the target itself is Markdown."
                ),
            },
            {
                "role": "user",
                "content": f"Requested Edit: {instruction}\n\nSource Content:\n{source_text}",
            },
        ],
    )
    output = (response.choices[0].message.content or "").strip()
    if not output:
        raise ValueError("Model returned empty edited content")
    return output


def _execute_image_edit(operations: list[dict[str, Any]], doc: dict, raw_bytes: bytes) -> dict[str, Any]:
    original_filename = doc.get("filename", "image.png")
    orig_ext = get_extension(original_filename)
    target_ext = orig_ext
    op_slugs: list[str] = []
    summaries: list[str] = []

    with Image.open(BytesIO(raw_bytes)) as opened:
        img = ImageOps.exif_transpose(opened)
        img.load()

    for step in operations:
        op = step["op"]
        params = step.get("params") or {}

        if op == "crop":
            w, h = img.size
            if "aspect_ratio" in params:
                rw, rh = (int(x) for x in str(params["aspect_ratio"]).split(":"))
                target_ratio = rw / rh
                current_ratio = w / h
                if current_ratio > target_ratio:
                    new_w = max(1, int(round(h * target_ratio)))
                    left = (w - new_w) // 2
                    box = (left, 0, left + new_w, h)
                else:
                    new_h = max(1, int(round(w / target_ratio)))
                    top = (h - new_h) // 2
                    box = (0, top, w, top + new_h)
                summaries.append(f"cropped to {rw}:{rh} ({box[2]-box[0]}×{box[3]-box[1]})")
            elif "margin_pct" in params:
                pct = float(params["margin_pct"]) / 100.0
                dx = int(round(w * pct))
                dy = int(round(h * pct))
                box = (dx, dy, max(dx + 1, w - dx), max(dy + 1, h - dy))
                summaries.append(f"cropped {params['margin_pct']:g}% from each edge")
            else:
                left = int(round(w * float(params["left_pct"]) / 100.0))
                top = int(round(h * float(params["top_pct"]) / 100.0))
                right = max(left + 1, int(round(w * float(params["right_pct"]) / 100.0)))
                bottom = max(top + 1, int(round(h * float(params["bottom_pct"]) / 100.0)))
                box = (left, top, right, bottom)
                summaries.append(f"cropped to {right - left}×{bottom - top}")
            img = img.crop(box)
            op_slugs.append("cropped")

        elif op == "resize":
            w, h = img.size
            if "scale" in params and params["scale"] is not None:
                scale = float(params["scale"])
                new_w = max(1, int(round(w * scale)))
                new_h = max(1, int(round(h * scale)))
            else:
                req_w = params.get("width")
                req_h = params.get("height")
                if req_w and req_h:
                    new_w, new_h = int(req_w), int(req_h)
                elif req_w:
                    new_w = int(req_w)
                    new_h = max(1, int(round(h * (new_w / w))))
                else:
                    new_h = int(req_h)
                    new_w = max(1, int(round(w * (new_h / h))))
            if new_w * new_h > MAX_IMAGE_PIXELS:
                raise ValueError(f"Requested size ({new_w}×{new_h}) exceeds maximum supported resolution.")
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            op_slugs.append(f"{new_w}x{new_h}")
            summaries.append(f"resized to {new_w}×{new_h}")

        elif op == "rotate":
            angle = float(params.get("angle", 90))
            clockwise = params.get("clockwise", True)
            pil_angle = -angle if clockwise else angle
            img = img.rotate(pil_angle, expand=True)
            op_slugs.append("rotated")
            summaries.append(f"rotated {angle:g}° {'clockwise' if clockwise else 'counter-clockwise'}")

        elif op == "flip":
            direction = str(params.get("direction", "horizontal")).lower()
            if direction == "vertical":
                img = ImageOps.flip(img)
                summaries.append("flipped vertically")
            else:
                img = ImageOps.mirror(img)
                summaries.append("flipped horizontally")
            op_slugs.append("flipped")

        elif op == "grayscale":
            has_alpha = img.mode in ("RGBA", "LA")
            alpha = img.getchannel("A") if has_alpha else None
            gray = ImageOps.grayscale(img)
            if has_alpha and alpha is not None:
                img = gray.convert("RGBA")
                img.putalpha(alpha)
            else:
                img = gray.convert("RGB")
            op_slugs.append("grayscale")
            summaries.append("converted to grayscale")

        elif op == "adjust":
            adj_parts = []
            for attr, enhancer_cls in (
                ("brightness", ImageEnhance.Brightness),
                ("contrast", ImageEnhance.Contrast),
                ("sharpness", ImageEnhance.Sharpness),
                ("color", ImageEnhance.Color),
            ):
                if attr in params and params[attr] is not None:
                    factor = max(0.05, min(5.0, float(params[attr])))
                    if img.mode not in ("RGB", "RGBA", "L"):
                        img = img.convert("RGB")
                    img = enhancer_cls(img).enhance(factor)
                    adj_parts.append(f"{attr} {factor:g}x")
            if adj_parts:
                op_slugs.append("adjusted")
                summaries.append("adjusted " + ", ".join(adj_parts))

        elif op == "blur":
            radius = max(0.1, min(50.0, float(params.get("radius", 3.0))))
            img = img.filter(ImageFilter.GaussianBlur(radius=radius))
            op_slugs.append("blurred")
            summaries.append(f"applied Gaussian blur (radius {radius:g})")

        elif op == "watermark":
            wm_text = str(params.get("text", "")).strip()
            pos = str(params.get("position", "bottom-right")).lower()
            base = img.convert("RGBA")
            overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)
            font = ImageFont.load_default()
            bbox = draw.textbbox((0, 0), wm_text, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            pad = max(12, min(base.size) // 40)
            bw, bh = base.size
            positions = {
                "top-left": (pad, pad),
                "top-right": (max(pad, bw - tw - pad), pad),
                "bottom-left": (pad, max(pad, bh - th - pad)),
                "bottom-right": (max(pad, bw - tw - pad), max(pad, bh - th - pad)),
                "center": ((bw - tw) // 2, (bh - th) // 2),
            }
            x, y = positions.get(pos, positions["bottom-right"])
            draw.rectangle((x - 6, y - 4, x + tw + 6, y + th + 4), fill=(0, 0, 0, 128))
            draw.text((x, y), wm_text, fill=(255, 255, 255, 230), font=font)
            img = Image.alpha_composite(base, overlay)
            op_slugs.append("watermarked")
            summaries.append(f"added text watermark '{wm_text}'")

        elif op == "strip_metadata":
            clean = Image.new(img.mode, img.size)
            if img.mode == "P":
                palette = img.getpalette()
                if palette:
                    clean.putpalette(palette)
            clean.putdata(list(img.getdata()))
            img = clean
            op_slugs.append("clean")
            summaries.append("stripped EXIF/metadata")

        elif op == "convert":
            fmt = str(params.get("target_format", "png")).lower().lstrip(".")
            _, target_ext, _ = IMAGE_FORMAT_TO_PIL[fmt]
            op_slugs.append("converted")
            summaries.append(f"converted to {fmt.upper()}")

    pil_format, final_ext, final_mime = IMAGE_FORMAT_TO_PIL[target_ext.lstrip(".")]
    if pil_format == "JPEG" and img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        bg.paste(rgba, mask=rgba.getchannel("A"))
        img = bg
    elif pil_format == "JPEG" and img.mode != "RGB":
        img = img.convert("RGB")

    buf = BytesIO()
    save_kwargs: dict[str, Any] = {}
    if pil_format in ("JPEG", "WEBP"):
        save_kwargs["quality"] = 92
    img.save(buf, format=pil_format, **save_kwargs)
    out_bytes = buf.getvalue()

    if 4 * ((len(out_bytes) + 2) // 3) > MAX_IMAGE_BASE64_BYTES * 2:
        raise ValueError("Generated image exceeds the maximum supported output size.")

    slug = "_".join(dict.fromkeys(op_slugs)) or "edited"
    out_filename = _build_output_filename(original_filename, slug, final_ext)
    return {
        "bytes": out_bytes,
        "filename": out_filename,
        "mime_type": final_mime,
        "type": "image",
        "preview_text": None,
        "summary": "; ".join(summaries) if summaries else "edited image",
        "limitation_note": None,
    }


def _execute_text_edit(operations: list[dict[str, Any]], doc: dict, raw_bytes: bytes, llm_client=None) -> dict[str, Any]:
    original_filename = doc.get("filename", "notes.txt")
    ext = get_extension(original_filename)
    text = raw_bytes.decode("utf-8", errors="replace")
    summaries: list[str] = []
    slugs: list[str] = []

    for step in operations:
        op = step["op"]
        params = step.get("params") or {}
        if op == "replace_text":
            find_s = str(params["find"])
            repl_s = str(params.get("replace", ""))
            case_sensitive = params.get("case_sensitive", True)
            if case_sensitive:
                count = text.count(find_s)
                text = text.replace(find_s, repl_s)
            else:
                pattern = re.compile(re.escape(find_s), re.IGNORECASE)
                text, count = pattern.subn(lambda _: repl_s, text)
            summaries.append(f"replaced {count} occurrence(s) of '{find_s}'")
            slugs.append("edited")
        elif op == "append_text":
            addition = str(params.get("text", ""))
            sep = "\n" if text and not text.endswith("\n") else ""
            text = f"{text}{sep}{addition}"
            summaries.append("appended text")
            slugs.append("edited")
        elif op == "prepend_text":
            addition = str(params.get("text", ""))
            sep = "\n" if addition and not addition.endswith("\n") else ""
            text = f"{addition}{sep}{text}"
            summaries.append("prepended text")
            slugs.append("edited")
        elif op == "filter_lines":
            mode = params.get("mode", "remove_blank")
            pat = str(params.get("pattern", ""))
            lines = text.splitlines()
            if mode == "remove_blank":
                lines = [ln for ln in lines if ln.strip()]
                summaries.append("removed blank lines")
            elif mode == "keep_matching" and pat:
                lines = [ln for ln in lines if pat.lower() in ln.lower()]
                summaries.append(f"kept lines matching '{pat}'")
            elif mode == "remove_matching" and pat:
                lines = [ln for ln in lines if pat.lower() not in ln.lower()]
                summaries.append(f"removed lines matching '{pat}'")
            text = "\n".join(lines)
            slugs.append("filtered")
        elif op == "ai_edit":
            instruction = str(params.get("instruction", "Apply requested edit"))
            text = _run_llm_text_transform(instruction, text, FORMAT_CAPABILITIES[ext]["label"], llm_client)
            summaries.append("applied requested text edits")
            slugs.append("edited")

    out_bytes = text.encode("utf-8")
    out_filename = _build_output_filename(original_filename, "_".join(dict.fromkeys(slugs)) or "edited", ext)
    return {
        "bytes": out_bytes,
        "filename": out_filename,
        "mime_type": TEXT_MIME_BY_EXTENSION[ext],
        "type": "text",
        "preview_text": text[:MAX_PREVIEW_TEXT_CHARS],
        "summary": "; ".join(summaries) if summaries else "edited text file",
        "limitation_note": None,
    }


def _set_json_path(data: Any, path: str, value: Any) -> Any:
    parts = [p for p in path.split(".") if p]
    if not parts:
        return data
    curr = data
    for key in parts[:-1]:
        if isinstance(curr, dict):
            if key not in curr or not isinstance(curr[key], (dict, list)):
                curr[key] = {}
            curr = curr[key]
        else:
            raise ValueError(f"Cannot traverse non-object at '{key}'")
    if isinstance(curr, dict):
        curr[parts[-1]] = value
    else:
        raise ValueError("Target JSON parent is not an object")
    return data


def _delete_json_path(data: Any, path: str) -> Any:
    parts = [p for p in path.split(".") if p]
    if not parts:
        return data
    curr = data
    for key in parts[:-1]:
        if isinstance(curr, dict) and key in curr:
            curr = curr[key]
        else:
            return data
    if isinstance(curr, dict):
        curr.pop(parts[-1], None)
    return data


def _rename_json_key(obj: Any, old_key: str, new_key: str) -> Any:
    if isinstance(obj, dict):
        new_obj = {}
        for k, v in obj.items():
            nk = new_key if k == old_key else k
            new_obj[nk] = _rename_json_key(v, old_key, new_key)
        return new_obj
    if isinstance(obj, list):
        return [_rename_json_key(item, old_key, new_key) for item in obj]
    return obj


def _match_condition(val: Any, operator: str, target: Any) -> bool:
    if operator == "contains":
        return str(target).lower() in str(val).lower()
    if operator in {"gt", "lt", "gte", "lte"}:
        try:
            a, b = float(val), float(target)
        except (TypeError, ValueError):
            a, b = str(val), str(target)
        return {"gt": a > b, "lt": a < b, "gte": a >= b, "lte": a <= b}[operator]
    if operator == "neq":
        return str(val) != str(target)
    return str(val) == str(target)


def _execute_json_edit(operations: list[dict[str, Any]], doc: dict, raw_bytes: bytes, llm_client=None) -> dict[str, Any]:
    original_filename = doc.get("filename", "data.json")
    data = json.loads(raw_bytes.decode("utf-8"))
    indent: int | None = 2
    separators = (", ", ": ")
    sort_keys = False
    summaries: list[str] = []
    slug = "edited"

    for step in operations:
        op = step["op"]
        params = step.get("params") or {}
        if op == "format_json":
            mode = params.get("mode", "pretty")
            sort_keys = bool(params.get("sort_keys", False))
            if mode == "minify":
                indent = None
                separators = (",", ":")
                slug = "minified"
                summaries.append("minified JSON" + (" with sorted keys" if sort_keys else ""))
            else:
                indent = 2
                separators = (", ", ": ")
                slug = "formatted"
                summaries.append("formatted JSON" + (" with sorted keys" if sort_keys else ""))
        elif op == "set_key":
            data = _set_json_path(data, str(params["path"]), params.get("value"))
            summaries.append(f"set key '{params['path']}'")
        elif op == "delete_key":
            data = _delete_json_path(data, str(params["path"]))
            summaries.append(f"deleted key '{params['path']}'")
        elif op == "rename_key":
            data = _rename_json_key(data, str(params["old_key"]), str(params["new_key"]))
            summaries.append(f"renamed key '{params['old_key']}' to '{params['new_key']}'")
        elif op == "filter_items":
            if not isinstance(data, list):
                raise ValueError("Item filtering requires a top-level JSON array")
            field = str(params["field"])
            operator = str(params.get("operator", "eq"))
            target = params.get("value")
            data = [item for item in data if isinstance(item, dict) and _match_condition(item.get(field), operator, target)]
            slug = "filtered"
            summaries.append(f"filtered JSON array by {field}")
        elif op == "ai_edit":
            raw_json = json.dumps(data, indent=2, ensure_ascii=False)
            edited_raw = _run_llm_text_transform(str(params.get("instruction", "")), raw_json, "JSON file", llm_client)
            cleaned = edited_raw.strip()
            if cleaned.startswith("```"):
                cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
            try:
                data = json.loads(cleaned)
            except json.JSONDecodeError:
                parsed = _extract_json_object(cleaned)
                if parsed is None:
                    raise ValueError("Model returned invalid JSON for the requested edit.")
                data = parsed
            summaries.append("applied structured JSON edit")

    out_text = json.dumps(data, indent=indent, separators=separators, sort_keys=sort_keys, ensure_ascii=False)
    out_bytes = out_text.encode("utf-8")
    return {
        "bytes": out_bytes,
        "filename": _build_output_filename(original_filename, slug, ".json"),
        "mime_type": TEXT_MIME_BY_EXTENSION[".json"],
        "type": "text",
        "preview_text": out_text[:MAX_PREVIEW_TEXT_CHARS],
        "summary": "; ".join(summaries) if summaries else "edited JSON file",
        "limitation_note": None,
    }


def _execute_csv_edit(operations: list[dict[str, Any]], doc: dict, raw_bytes: bytes) -> dict[str, Any]:
    original_filename = doc.get("filename", "data.csv")
    text = raw_bytes.decode("utf-8", errors="replace")
    rows = list(csv.reader(StringIO(text)))
    if not rows:
        raise ValueError("CSV file is empty")

    headers = list(rows[0])
    body = [list(r) for r in rows[1:]]
    summaries: list[str] = []
    slug = "edited"

    for step in operations:
        op = step["op"]
        params = step.get("params") or {}
        if op == "trim_whitespace":
            headers = [h.strip() for h in headers]
            body = [[c.strip() for c in r] for r in body]
            summaries.append("trimmed whitespace from cells")
            slug = "cleaned"
        elif op == "deduplicate":
            col = params.get("column")
            seen = set()
            deduped = []
            col_idx = headers.index(col) if col and col in headers else None
            for r in body:
                key = r[col_idx] if (col_idx is not None and col_idx < len(r)) else tuple(r)
                if key not in seen:
                    seen.add(key)
                    deduped.append(r)
            removed = len(body) - len(deduped)
            body = deduped
            summaries.append(f"removed {removed} duplicate row(s)")
            slug = "deduplicated"
        elif op == "filter_rows":
            col = str(params["column"])
            idx = headers.index(col)
            operator = str(params.get("operator", "eq"))
            target = params.get("value", "")
            body = [r for r in body if idx < len(r) and _match_condition(r[idx], operator, target)]
            summaries.append(f"filtered rows where {col} {operator} {target} ({len(body)} remaining)")
            slug = "filtered"
        elif op == "select_columns":
            cols = list(params["columns"])
            indices = [headers.index(c) for c in cols]
            headers = cols
            body = [[r[i] if i < len(r) else "" for i in indices] for r in body]
            summaries.append(f"selected columns: {', '.join(cols)}")
        elif op == "drop_columns":
            drop_set = set(params["columns"])
            keep_indices = [i for i, h in enumerate(headers) if h not in drop_set]
            headers = [headers[i] for i in keep_indices]
            body = [[r[i] if i < len(r) else "" for i in keep_indices] for r in body]
            summaries.append(f"dropped column(s): {', '.join(params['columns'])}")
        elif op == "rename_column":
            old_name = str(params["old_name"])
            new_name = str(params["new_name"])
            idx = headers.index(old_name)
            headers[idx] = new_name
            summaries.append(f"renamed column '{old_name}' to '{new_name}'")
        elif op == "sort_rows":
            col = str(params["column"])
            idx = headers.index(col)
            desc = bool(params.get("descending", False))

            def _sort_key(row: list[str]):
                val = row[idx] if idx < len(row) else ""
                try:
                    return (0, float(val), "")
                except ValueError:
                    return (1, 0.0, val.lower())

            body.sort(key=_sort_key, reverse=desc)
            summaries.append(f"sorted rows by '{col}' ({'descending' if desc else 'ascending'})")
            slug = "sorted"
        elif op == "replace_value":
            find_s = str(params.get("find", ""))
            repl_s = str(params.get("replace", ""))
            col = params.get("column")
            col_idx = headers.index(col) if col and col in headers else None
            for r in body:
                for i in range(len(r)):
                    if col_idx is None or i == col_idx:
                        r[i] = r[i].replace(find_s, repl_s)
            summaries.append(f"replaced '{find_s}' with '{repl_s}'")
        elif op == "add_column":
            name = str(params.get("name", "new_column"))
            val = str(params.get("value", ""))
            headers.append(name)
            for r in body:
                r.append(val)
            summaries.append(f"added column '{name}'")

    out_buf = StringIO()
    writer = csv.writer(out_buf, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(body)
    out_text = out_buf.getvalue()
    return {
        "bytes": out_text.encode("utf-8"),
        "filename": _build_output_filename(original_filename, slug, ".csv"),
        "mime_type": TEXT_MIME_BY_EXTENSION[".csv"],
        "type": "text",
        "preview_text": out_text[:MAX_PREVIEW_TEXT_CHARS],
        "summary": "; ".join(summaries) if summaries else "edited CSV file",
        "limitation_note": None,
    }


def _execute_html_edit(operations: list[dict[str, Any]], doc: dict, raw_bytes: bytes) -> dict[str, Any]:
    original_filename = doc.get("filename", "page.html")
    html_text = raw_bytes.decode("utf-8", errors="replace")
    soup = BeautifulSoup(html_text, "html.parser")
    summaries: list[str] = []

    for step in operations:
        op = step["op"]
        params = step.get("params") or {}
        if op == "replace_text":
            find_s = str(params["find"])
            repl_s = str(params.get("replace", ""))
            count = 0
            for text_node in list(soup.find_all(string=True)):
                if text_node.parent and text_node.parent.name in ("script", "style"):
                    continue
                if find_s in str(text_node):
                    count += str(text_node).count(find_s)
                    text_node.replace_with(str(text_node).replace(find_s, repl_s))
            summaries.append(f"replaced {count} text occurrence(s) in HTML")
        elif op == "update_title":
            new_title = str(params.get("title", ""))
            if soup.title:
                soup.title.string = new_title
            else:
                head = soup.head or soup.new_tag("head")
                if not soup.head:
                    if soup.html:
                        soup.html.insert(0, head)
                    else:
                        soup.insert(0, head)
                title_tag = soup.new_tag("title")
                title_tag.string = new_title
                head.append(title_tag)
            summaries.append(f"updated page title to '{new_title}'")
        elif op == "remove_elements":
            selector = str(params["selector"])
            matches = soup.select(selector)
            for el in matches:
                el.decompose()
            summaries.append(f"removed {len(matches)} element(s) matching '{selector}'")
        elif op == "set_text":
            selector = str(params["selector"])
            new_text = str(params.get("text", ""))
            matches = soup.select(selector)
            for el in matches:
                el.string = new_text
            summaries.append(f"updated text for {len(matches)} element(s) matching '{selector}'")
        elif op == "append_html":
            frag = BeautifulSoup(str(params.get("html", "")), "html.parser")
            target = soup.body or soup
            target.append(frag)
            summaries.append("appended HTML content")
        elif op == "prettify":
            summaries.append("formatted HTML")

    out_html = soup.prettify() if any(s["op"] == "prettify" for s in operations) else str(soup)
    return {
        "bytes": out_html.encode("utf-8"),
        "filename": _build_output_filename(original_filename, "edited", ".html"),
        "mime_type": TEXT_MIME_BY_EXTENSION[".html"],
        "type": "text",
        "preview_text": out_html[:MAX_PREVIEW_TEXT_CHARS],
        "summary": "; ".join(summaries) if summaries else "edited HTML file",
        "limitation_note": "HTML serialization may normalize minor tag formatting.",
    }


def _replace_in_paragraph(para, find_s: str, repl_s: str) -> tuple[int, bool]:
    """Replace text inside a DOCX paragraph; returns (count, cross_run_fallback_used)."""
    if find_s not in para.text:
        return 0, False

    count = 0
    for run in para.runs:
        if find_s in run.text:
            c = run.text.count(find_s)
            run.text = run.text.replace(find_s, repl_s)
            count += c

    if count > 0 and find_s not in para.text:
        return count, False

    # Match spans multiple runs: replace at paragraph level (preserving paragraph style, simplifying run styles)
    full_text = para.text
    c = full_text.count(find_s)
    if c > 0:
        new_text = full_text.replace(find_s, repl_s)
        if para.runs:
            para.runs[0].text = new_text
            for extra in para.runs[1:]:
                extra.text = ""
        else:
            para.text = new_text
        return c, len(para.runs) > 1
    return 0, False


def _execute_docx_edit(operations: list[dict[str, Any]], doc: dict, raw_bytes: bytes, llm_client=None) -> dict[str, Any]:
    original_filename = doc.get("filename", "document.docx")
    summaries: list[str] = []
    limitation_notes: list[str] = []

    if len(operations) == 1 and operations[0]["op"] == "ai_rewrite_docx":
        instruction = str(operations[0].get("params", {}).get("instruction", "Rewrite document"))
        source_text = doc.get("content") or ""
        edited_text = _run_llm_text_transform(instruction, source_text, "DOCX document", llm_client)
        new_doc = docx.Document()
        for line in edited_text.splitlines():
            new_doc.add_paragraph(line)
        buf = BytesIO()
        new_doc.save(buf)
        return {
            "bytes": buf.getvalue(),
            "filename": _build_output_filename(original_filename, "edited", ".docx"),
            "mime_type": TEXT_MIME_BY_EXTENSION[".docx"],
            "type": "text",
            "preview_text": edited_text[:MAX_PREVIEW_TEXT_CHARS],
            "summary": "generated a clean rewritten DOCX document",
            "limitation_note": "Original DOCX styling, tables, headers/footers, and embedded images are not preserved in a regenerated document.",
        }

    docx_obj = docx.Document(BytesIO(raw_bytes))
    cross_run_simplified = False

    for step in operations:
        op = step["op"]
        params = step.get("params") or {}
        if op == "replace_text":
            find_s = str(params["find"])
            repl_s = str(params.get("replace", ""))
            total = 0
            for para in docx_obj.paragraphs:
                c, simplified = _replace_in_paragraph(para, find_s, repl_s)
                total += c
                cross_run_simplified = cross_run_simplified or simplified
            for table in docx_obj.tables:
                for row in table.rows:
                    for cell in row.cells:
                        for para in cell.paragraphs:
                            c, simplified = _replace_in_paragraph(para, find_s, repl_s)
                            total += c
                            cross_run_simplified = cross_run_simplified or simplified
            summaries.append(f"replaced {total} occurrence(s) of '{find_s}'")
        elif op == "append_paragraph":
            p_text = str(params.get("text", ""))
            if params.get("heading"):
                docx_obj.add_heading(p_text, level=1)
                summaries.append("appended a heading")
            else:
                docx_obj.add_paragraph(p_text)
                summaries.append("appended a paragraph")
        elif op == "remove_paragraph":
            target = str(params["contains"])
            removed = 0
            for para in list(docx_obj.paragraphs):
                if target in para.text:
                    p_el = para._element
                    p_el.getparent().remove(p_el)
                    removed += 1
            summaries.append(f"removed {removed} matching paragraph(s)")

    if cross_run_simplified:
        limitation_notes.append("Inline formatting on replaced spans that crossed multiple styled runs was simplified to the paragraph's base style.")

    buf = BytesIO()
    docx_obj.save(buf)
    preview_lines = [p.text for p in docx_obj.paragraphs if p.text.strip()]
    return {
        "bytes": buf.getvalue(),
        "filename": _build_output_filename(original_filename, "edited", ".docx"),
        "mime_type": TEXT_MIME_BY_EXTENSION[".docx"],
        "type": "text",
        "preview_text": "\n".join(preview_lines)[:MAX_PREVIEW_TEXT_CHARS],
        "summary": "; ".join(summaries) if summaries else "edited DOCX document",
        "limitation_note": " ".join(limitation_notes) if limitation_notes else None,
    }


def _execute_pdf_edit(operations: list[dict[str, Any]], doc: dict, raw_bytes: bytes, llm_client=None) -> dict[str, Any]:
    original_filename = doc.get("filename", "document.pdf")

    if len(operations) == 1 and operations[0]["op"] == "create_edited_pdf":
        instruction = str(operations[0].get("params", {}).get("instruction", "Edit document text"))
        source_text = doc.get("content") or ""
        edited_text = _run_llm_text_transform(instruction, source_text, "PDF document", llm_client)
        new_pdf = fitz.open()
        margin = 54
        page_w, page_h = 612, 792  # US Letter
        rect = fitz.Rect(margin, margin, page_w - margin, page_h - margin)
        remaining = edited_text
        # Chunk text cleanly across pages via insert_textbox fallback
        paragraphs = remaining.splitlines()
        current_chunk: list[str] = []
        for para in paragraphs:
            candidate = "\n".join(current_chunk + [para])
            if len(candidate) > 2600 and current_chunk:
                page = new_pdf.new_page(width=page_w, height=page_h)
                page.insert_textbox(rect, "\n".join(current_chunk), fontsize=11, fontname="helv")
                current_chunk = [para]
            else:
                current_chunk.append(para)
        if current_chunk or len(new_pdf) == 0:
            page = new_pdf.new_page(width=page_w, height=page_h)
            page.insert_textbox(rect, "\n".join(current_chunk), fontsize=11, fontname="helv")
        out_bytes = new_pdf.tobytes()
        new_pdf.close()
        return {
            "bytes": out_bytes,
            "filename": _build_output_filename(original_filename, "edited", ".pdf"),
            "mime_type": TEXT_MIME_BY_EXTENSION[".pdf"],
            "type": "text",
            "preview_text": edited_text[:MAX_PREVIEW_TEXT_CHARS],
            "summary": "generated a new text-only PDF",
            "limitation_note": "Original PDF layout, fonts, tables, and graphics are not preserved because this PDF was generated from edited plain text.",
        }

    pdf = fitz.open(stream=raw_bytes, filetype="pdf")
    summaries: list[str] = []
    slug = "edited"
    try:
        for step in operations:
            op = step["op"]
            params = step.get("params") or {}
            total_pages = len(pdf)

            if op == "rotate_pages":
                angle = int(params.get("angle", 90))
                req_pages = params.get("pages")
                target_indices = (
                    [p - 1 for p in req_pages if 1 <= int(p) <= total_pages]
                    if req_pages
                    else list(range(total_pages))
                )
                for idx in target_indices:
                    page = pdf[idx]
                    page.set_rotation((page.rotation + angle) % 360)
                slug = "rotated"
                summaries.append(f"rotated {len(target_indices)} page(s) by {angle}°")

            elif op == "extract_pages":
                keep_indices = [int(p) - 1 for p in params["pages"] if 1 <= int(p) <= total_pages]
                pdf.select(keep_indices)
                slug = "extracted"
                summaries.append(f"extracted {len(keep_indices)} page(s)")

            elif op == "delete_pages":
                delete_set = {int(p) - 1 for p in params["pages"] if 1 <= int(p) <= total_pages}
                keep_indices = [i for i in range(total_pages) if i not in delete_set]
                pdf.select(keep_indices)
                slug = "trimmed"
                summaries.append(f"removed {len(delete_set)} page(s)")

            elif op == "reorder_pages":
                order = params.get("order")
                if order == "reverse":
                    pdf.select(list(range(total_pages - 1, -1, -1)))
                    summaries.append("reversed page order")
                elif isinstance(order, list):
                    valid = [int(p) - 1 for p in order if 1 <= int(p) <= total_pages]
                    if valid:
                        pdf.select(valid)
                        summaries.append("reordered pages")
                slug = "reordered"

            elif op == "watermark":
                wm_text = str(params["text"]).strip()
                for page in pdf:
                    r = page.rect
                    box = fitz.Rect(36, r.height / 2 - 30, r.width - 36, r.height / 2 + 30)
                    page.insert_textbox(
                        box,
                        wm_text,
                        fontsize=28,
                        fontname="helv",
                        color=(0.55, 0.55, 0.55),
                        align=fitz.TEXT_ALIGN_CENTER,
                    )
                slug = "watermarked"
                summaries.append(f"stamped watermark '{wm_text}' across {total_pages} page(s)")

            elif op == "redact_text":
                target = str(params["target"])
                matches_found = 0
                for page in pdf:
                    rects = page.search_for(target)
                    for rect in rects:
                        page.add_redact_annot(rect, fill=(0, 0, 0))
                        matches_found += 1
                    if rects:
                        page.apply_redactions()
                slug = "redacted"
                summaries.append(f"redacted {matches_found} occurrence(s) of '{target}'")

        out_bytes = pdf.tobytes(garbage=3, deflate=True)
        preview_text = "\n\n".join(pdf[i].get_text() for i in range(min(3, len(pdf)))).strip()[:MAX_PREVIEW_TEXT_CHARS]
    finally:
        pdf.close()

    return {
        "bytes": out_bytes,
        "filename": _build_output_filename(original_filename, slug, ".pdf"),
        "mime_type": TEXT_MIME_BY_EXTENSION[".pdf"],
        "type": "text",
        "preview_text": preview_text or None,
        "summary": "; ".join(summaries) if summaries else "edited PDF document",
        "limitation_note": None,
    }


def execute_edit_plan(plan: dict[str, Any], doc: dict, llm_client=None) -> dict[str, Any]:
    """Execute a pre-validated edit plan and return one generated output payload."""
    ext = get_extension(doc.get("filename", ""))
    raw_bytes, _ = get_document_raw_bytes(doc)
    if not raw_bytes:
        raise ValueError("Original document bytes are unavailable")

    operations = plan.get("operations") or []
    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        result = _execute_image_edit(operations, doc, raw_bytes)
    elif ext in {".txt", ".md"}:
        result = _execute_text_edit(operations, doc, raw_bytes, llm_client=llm_client)
    elif ext == ".json":
        result = _execute_json_edit(operations, doc, raw_bytes, llm_client=llm_client)
    elif ext == ".csv":
        result = _execute_csv_edit(operations, doc, raw_bytes)
    elif ext == ".html":
        result = _execute_html_edit(operations, doc, raw_bytes)
    elif ext == ".docx":
        result = _execute_docx_edit(operations, doc, raw_bytes, llm_client=llm_client)
    elif ext == ".pdf":
        result = _execute_pdf_edit(operations, doc, raw_bytes, llm_client=llm_client)
    else:
        raise ValueError(f"Unsupported format: {ext}")

    if len(result["bytes"]) > MAX_GENERATED_FILE_BYTES:
        raise ValueError("Generated file exceeds maximum supported output size.")
    return result


def process_document_edit_request(user_message: str, doc: dict | None, llm_client=None) -> dict[str, Any]:
    """Top-level entry point for Document Agent editing in chat.

    Returns:
        - ``{"handled": False}`` when the message is Q&A/analysis rather than a file edit.
        - ``{"handled": True, "success": False, "reply": str}`` when capability validation rejects the edit.
        - ``{"handled": True, "success": True, "reply": str, "output": dict}`` on successful generation.
    """
    if not has_edit_intent(user_message, doc):
        return {"handled": False}

    plan = plan_document_edit(user_message, doc, llm_client=llm_client)
    if plan.get("planner_error"):
        ext = get_extension(doc.get("filename", ""))
        cap = FORMAT_CAPABILITIES.get(ext, {})
        summary = cap.get("summary")
        hint = f" For this {cap['label']}, I can {summary}." if summary else ""
        return {
            "handled": True,
            "success": False,
            "reply": f"I couldn't clearly interpret that edit instruction for **{doc.get('filename', 'this file')}**. Please specify the exact change you want.{hint}",
        }
    if plan.get("needs_clarification") or plan.get("intent") == "clarify":
        ext = get_extension(doc.get("filename", ""))
        return {
            "handled": True,
            "success": False,
            "reply": plan.get("clarification_prompt") or _clarify_reply(ext, doc.get("filename", "")),
        }
    if plan.get("intent") == "qa" or not plan.get("is_edit_request"):
        return {"handled": False}

    is_valid, rejection_reason = validate_edit_plan(plan, doc)
    if not is_valid:
        return {
            "handled": True,
            "success": False,
            "reply": rejection_reason or "I can't apply that edit to this file format yet.",
        }

    try:
        output = execute_edit_plan(plan, doc, llm_client=llm_client)
    except ValueError as exc:
        return {
            "handled": True,
            "success": False,
            "reply": str(exc),
        }
    except Exception as exc:
        logger.exception("[Document Editor] execution failed: exception_type=%s", type(exc).__name__)
        return {
            "handled": True,
            "success": False,
            "reply": "I couldn't apply that edit cleanly to the file. Please check the request and try again.",
        }

    reply_parts = [
        f"Done — I {output['summary']} and prepared **{output['filename']}** for download (your original file was left untouched)."
    ]
    if output.get("limitation_note"):
        reply_parts.append(f"Note: {output['limitation_note']}")

    return {
        "handled": True,
        "success": True,
        "reply": "\n\n".join(reply_parts),
        "output": output,
    }
