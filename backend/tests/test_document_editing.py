"""Offline tests for Document Agent Phase 1: basic editing, capability validation, and delivery."""

import asyncio
import base64
import json
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import docx
import pymupdf as fitz
from fastapi.testclient import TestClient
from PIL import Image

from backend.core.document_editor import (
    has_edit_intent,
    process_document_edit_request,
    validate_edit_plan,
)
from backend.core.document_processor import get_document_raw_bytes, process_document
from backend.core.security import create_access_token
from backend.main import app
from backend.services import chatbot


def _image_bytes(fmt: str, size: tuple[int, int] = (40, 20), mode: str = "RGB") -> bytes:
    buf = BytesIO()
    color = (20, 80, 140, 200) if mode == "RGBA" else (20, 80, 140)
    Image.new(mode, size, color=color).save(buf, format=fmt)
    return buf.getvalue()


def _pdf_bytes(pages: list[str]) -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _docx_bytes(paragraphs: list[str], table_rows: list[list[str]] | None = None) -> bytes:
    doc = docx.Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    if table_rows:
        tbl = doc.add_table(rows=len(table_rows), cols=len(table_rows[0]))
        for r_idx, row in enumerate(table_rows):
            for c_idx, val in enumerate(row):
                tbl.cell(r_idx, c_idx).text = val
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


class FakeUpload:
    def __init__(self, filename: str, content_type: str, data: bytes):
        self.filename = filename
        self.content_type = content_type
        self._data = data

    async def read(self):
        return self._data

    async def seek(self, _pos):
        return None


class RawPreservationTests(unittest.TestCase):
    def test_text_upload_preserves_exact_raw_bytes(self):
        raw_docx = _docx_bytes(["Hello Acme"], [["Col1", "Col2"], ["Acme", "100"]])
        processed = asyncio.run(
            process_document(
                FakeUpload(
                    "contract.docx",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    raw_docx,
                )
            )
        )
        self.assertEqual(processed["type"], "text")
        self.assertEqual(processed["raw_bytes"], raw_docx)

        recovered, is_exact = get_document_raw_bytes(
            {"type": "text", "content": processed["content"], "raw_content": processed["raw_bytes"]}
        )
        self.assertTrue(is_exact)
        self.assertEqual(recovered, raw_docx)

    def test_legacy_text_doc_falls_back_gracefully(self):
        recovered, is_exact = get_document_raw_bytes({"type": "text", "content": "plain fallback"})
        self.assertFalse(is_exact)
        self.assertEqual(recovered, b"plain fallback")


class ImageEditingTests(unittest.TestCase):
    def _doc(self, filename: str, fmt: str, size=(40, 20), mode="RGB"):
        raw = _image_bytes(fmt, size=size, mode=mode)
        return {
            "document_id": "img-1",
            "filename": filename,
            "type": "image",
            "mime_type": f"image/{'jpeg' if fmt == 'JPEG' else fmt.lower()}",
            "content": base64.b64encode(raw).decode("ascii"),
        }, raw

    def test_crop_resize_grayscale_rotate_flip_convert(self):
        doc, orig_raw = self._doc("photo.png", "PNG", size=(40, 20), mode="RGBA")
        res = process_document_edit_request("Crop to 1:1 square and make it grayscale and convert to jpg", doc)
        self.assertTrue(res["handled"])
        self.assertTrue(res["success"])
        out = res["output"]
        self.assertTrue(out["filename"].endswith(".jpg"))
        self.assertNotEqual(out["filename"], "photo.png")
        self.assertEqual(out["mime_type"], "image/jpeg")
        with Image.open(BytesIO(out["bytes"])) as edited:
            self.assertEqual(edited.size, (20, 20))
            self.assertEqual(edited.format, "JPEG")
        # Original doc untouched
        self.assertEqual(base64.b64decode(doc["content"]), orig_raw)

        for ext, fmt in [(".jpg", "JPEG"), (".jpeg", "JPEG"), (".webp", "WEBP")]:
            d, _ = self._doc(f"sample{ext}", fmt, size=(30, 20))
            r = process_document_edit_request("Rotate 90 degrees clockwise and flip horizontally", d)
            self.assertTrue(r["success"])
            with Image.open(BytesIO(r["output"]["bytes"])) as ed:
                self.assertEqual(ed.size, (20, 30))

    def test_rejects_unsupported_image_object_removal_before_execution(self):
        doc, _ = self._doc("street.png", "PNG")
        res = process_document_edit_request("Remove the person in the background", doc)
        self.assertTrue(res["handled"])
        self.assertFalse(res["success"])
        self.assertIn("isn't supported yet", res["reply"])
        self.assertIn("crop", res["reply"].lower())
        self.assertNotIn("output", res)


class DocumentFormatEditingTests(unittest.TestCase):
    def test_txt_and_md_edits(self):
        for ext in (".txt", ".md"):
            doc = {
                "filename": f"notes{ext}",
                "type": "text",
                "content": "Hello World\n\nHello World",
                "raw_content": b"Hello World\n\nHello World\n",
            }
            res = process_document_edit_request('Replace "World" with "Axiom"', doc)
            self.assertTrue(res["success"])
            self.assertTrue(res["output"]["filename"].endswith(ext))
            self.assertIn(b"Hello Axiom", res["output"]["bytes"])

            res2 = process_document_edit_request("Remove all blank lines", doc)
            self.assertTrue(res2["success"])
            self.assertEqual(res2["output"]["bytes"].decode("utf-8"), "Hello World\nHello World")

    def test_json_format_and_minify(self):
        raw = b'{"z": 1, "a": 2}'
        doc = {"filename": "config.json", "type": "text", "content": raw.decode(), "raw_content": raw}
        res = process_document_edit_request("Pretty print and sort keys", doc)
        self.assertTrue(res["success"])
        self.assertEqual(res["output"]["filename"], "config_formatted.json")
        self.assertEqual(list(json.loads(res["output"]["bytes"]).keys()), ["a", "z"])

        res_min = process_document_edit_request("Minify this json", doc)
        self.assertTrue(res_min["success"])
        self.assertEqual(res_min["output"]["bytes"], b'{"a": 2,"z": 1}' if False else b'{"z":1,"a":2}')

    def test_csv_deduplicate_and_reject_charts(self):
        raw = b"name,amount\nAlice,10\nAlice,10\nBob,25\n"
        doc = {"filename": "sales.csv", "type": "text", "content": raw.decode(), "raw_content": raw}
        res = process_document_edit_request("Remove duplicates from this CSV", doc)
        self.assertTrue(res["success"])
        self.assertEqual(res["output"]["filename"], "sales_deduplicated.csv")
        self.assertEqual(res["output"]["bytes"].decode().strip().splitlines(), ["name,amount", "Alice,10", "Bob,25"])

        bad = process_document_edit_request("Add a pivot chart and bold header cells", doc)
        self.assertTrue(bad["handled"])
        self.assertFalse(bad["success"])
        self.assertIn("isn't supported yet", bad["reply"])

    def test_html_prettify_and_strip_scripts(self):
        raw = b"<html><body><h1>Title</h1><script>alert(1)</script><p>Body</p></body></html>"
        doc = {"filename": "index.html", "type": "text", "content": "Title Body", "raw_content": raw}
        res = process_document_edit_request("Remove all scripts from this HTML", doc)
        self.assertTrue(res["success"])
        self.assertNotIn(b"<script>", res["output"]["bytes"])
        self.assertIn(b"<h1>Title</h1>", res["output"]["bytes"])

    def test_docx_replace_text_preserves_tables(self):
        raw = _docx_bytes(["Agreement with Acme Corp."], [["Vendor", "Status"], ["Acme Corp.", "Active"]])
        doc = {"filename": "agreement.docx", "type": "text", "content": "Agreement with Acme Corp.", "raw_content": raw}
        res = process_document_edit_request('Replace "Acme Corp." with "Beta LLC"', doc)
        self.assertTrue(res["success"])
        edited_doc = docx.Document(BytesIO(res["output"]["bytes"]))
        self.assertIn("Beta LLC", edited_doc.paragraphs[0].text)
        self.assertEqual(edited_doc.tables[0].cell(1, 0).text, "Beta LLC")

    def test_pdf_rotate_delete_redact_and_reject_layout_reflow(self):
        raw = _pdf_bytes(["Secret token: ABC123", "Page two content", "Page three content"])
        doc = {"filename": "report.pdf", "type": "text", "content": "Secret token: ABC123", "raw_content": raw}

        rot = process_document_edit_request("Rotate page 1 by 90 degrees", doc)
        self.assertTrue(rot["success"])
        pdf_rot = fitz.open(stream=rot["output"]["bytes"], filetype="pdf")
        self.assertEqual(pdf_rot[0].rotation, 90)
        self.assertEqual(pdf_rot[1].rotation, 0)
        pdf_rot.close()

        delete_res = process_document_edit_request("Delete page 2", doc)
        self.assertTrue(delete_res["success"])
        pdf_del = fitz.open(stream=delete_res["output"]["bytes"], filetype="pdf")
        self.assertEqual(len(pdf_del), 2)
        pdf_del.close()

        redact_res = process_document_edit_request('Redact "ABC123"', doc)
        self.assertTrue(redact_res["success"])
        pdf_red = fitz.open(stream=redact_res["output"]["bytes"], filetype="pdf")
        self.assertNotIn("ABC123", pdf_red[0].get_text())
        pdf_red.close()

        reflow_bad = process_document_edit_request(
            "Rewrite paragraph 2 in-place while keeping the exact original layout and fonts",
            doc,
        )
        self.assertTrue(reflow_bad["handled"])
        self.assertFalse(reflow_bad["success"])
        self.assertIn("isn't supported yet", reflow_bad["reply"])

    def test_legacy_pdf_without_raw_content_is_rejected_cleanly_for_page_ops(self):
        legacy_pdf = {"filename": "old.pdf", "type": "text", "content": "Extracted text only"}
        is_valid, reason = validate_edit_plan(
            {"is_edit_request": True, "operations": [{"op": "rotate_pages", "params": {"angle": 90}}]},
            legacy_pdf,
        )
        self.assertFalse(is_valid)
        self.assertIn("re-upload", reason.lower())


class QaPreservationAndRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.token = create_access_token({"sub": "editor_test_user"})
        self.headers = {"Authorization": f"Bearer {self.token}"}

    def test_qa_queries_do_not_trigger_edit_intent(self):
        csv_doc = {"filename": "report.csv", "type": "text", "content": "status,total\napproved,32"}
        img_doc = {"filename": "pic.png", "type": "image", "content": "abc"}
        pdf_doc = {"filename": "notes.pdf", "type": "text", "content": "Quarterly numbers"}
        self.assertFalse(has_edit_intent("Filter to the approved row.", csv_doc))
        self.assertFalse(has_edit_intent("What is in this image?", img_doc))
        self.assertFalse(has_edit_intent("Summarize this PDF", pdf_doc))
        self.assertFalse(has_edit_intent("What changed in Q2?", pdf_doc))

    def test_chat_edit_flow_saves_generated_file_without_mutating_original(self):
        raw = _image_bytes("PNG", size=(20, 20))
        doc = {
            "document_id": "doc-img-99",
            "filename": "avatar.png",
            "type": "image",
            "mime_type": "image/png",
            "content": base64.b64encode(raw).decode("ascii"),
        }
        initial_conv = {"_id": "conv-1", "title": "Image Edit"}
        updated_conv = {"_id": "conv-1", "title": "Image Edit", "messages": [{"role": "user", "content": "Make it grayscale"}]}

        saved_gen = {
            "file_id": "gen-1",
            "filename": "avatar_grayscale.png",
            "mime_type": "image/png",
            "type": "image",
            "size_bytes": 120,
            "preview_text": None,
        }

        with (
            patch.object(chatbot, "get_conversation", side_effect=[initial_conv, updated_conv]),
            patch.object(chatbot, "get_document", return_value=doc),
            patch.object(chatbot, "update_conversation_active_document"),
            patch.object(chatbot, "get_user_settings", return_value={"ai": {}, "memory": {"memory_enabled": False}}),
            patch.object(chatbot, "save_message") as mock_save_msg,
            patch.object(chatbot, "save_generated_file", return_value=saved_gen) as mock_save_gen,
        ):
            res = chatbot.chat(
                "editor_test_user",
                "conv-1",
                "Make it grayscale",
                document_id="doc-img-99",
            )

        self.assertEqual(res["generated_file"], saved_gen)
        self.assertIn("avatar_grayscale.png", res["response"])
        mock_save_gen.assert_called_once()
        # Assistant save_message received generated_file
        assistant_call_kwargs = mock_save_msg.call_args_list[-1].kwargs
        self.assertEqual(assistant_call_kwargs["generated_file"], saved_gen)

    def test_generated_file_download_and_preview_endpoints(self):
        png_data = _image_bytes("PNG", size=(12, 12))
        gen_record = {
            "file_id": "gen-123",
            "user_id": "editor_test_user",
            "filename": "avatar_grayscale.png",
            "mime_type": "image/png",
            "type": "image",
            "size_bytes": len(png_data),
            "content": png_data,
            "preview_text": None,
        }
        with patch("backend.routes.documents.get_generated_file", return_value=gen_record):
            dl = self.client.get("/documents/generated/gen-123/download", headers=self.headers)
            pv = self.client.get("/documents/generated/gen-123/preview", headers=self.headers)

        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.content, png_data)
        self.assertIn('attachment; filename="avatar_grayscale.png"', dl.headers["content-disposition"])

        self.assertEqual(pv.status_code, 200)
        self.assertEqual(pv.json()["content"], base64.b64encode(png_data).decode("ascii"))

        unauth = self.client.get("/documents/generated/gen-123/download")
        self.assertEqual(unauth.status_code, 401)

    def test_upload_route_passes_raw_bytes_to_save_document(self):
        raw_docx = _docx_bytes(["Original paragraph"], [["A", "B"], ["1", "2"]])
        with patch(
            "backend.routes.documents.save_document",
            return_value={
                "document_id": "doc-new-1",
                "filename": "sample.docx",
                "type": "text",
                "mime_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            },
        ) as mock_save:
            res = self.client.post(
                "/documents/upload",
                headers=self.headers,
                files={
                    "file": (
                        "sample.docx",
                        raw_docx,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                },
            )
        self.assertEqual(res.status_code, 201)
        self.assertEqual(mock_save.call_args.kwargs["raw_bytes"], raw_docx)
        self.assertEqual(mock_save.call_args.kwargs["size_bytes"], len(raw_docx))

    def test_llm_planner_unsupported_and_ai_text_edit(self):
        doc = {
            "filename": "draft.md",
            "type": "text",
            "content": "# Draft\n\nThis has a tpyo.",
            "raw_content": b"# Draft\n\nThis has a tpyo.",
        }

        class FakeLLM:
            def __init__(self, replies):
                self._replies = iter(replies)
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

            def _create(self, **_kwargs):
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=next(self._replies)))]
                )

        # 1. Valid LLM-planned ai_edit
        llm_edit = FakeLLM(
            [
                '{"is_edit_request": true, "operations": [{"op": "ai_edit", "params": {"instruction": "Fix typos"}}]}',
                "# Draft\n\nThis has a typo.",
            ]
        )
        res = process_document_edit_request("Fix typos in this markdown and give me an updated file", doc, llm_client=llm_edit)
        self.assertTrue(res["handled"])
        self.assertTrue(res["success"])
        self.assertEqual(res["output"]["bytes"].decode("utf-8"), "# Draft\n\nThis has a typo.")
        self.assertEqual(res["output"]["filename"], "draft_edited.md")

        # 2. Planner recognizes Q&A question disguised with edit words
        llm_qa = FakeLLM(['{"is_edit_request": false}'])
        qa_res = process_document_edit_request("Edit this? No, just explain what changed.", doc, llm_client=llm_qa)
        self.assertFalse(qa_res["handled"])

    def test_natural_phrasing_vague_clarify_and_planner_error_resilience(self):
        txt_doc = {
            "document_id": "doc-txt-1",
            "filename": "Test-texts.txt",
            "type": "text",
            "content": "Hi!",
            "raw_content": b"Hi!",
        }
        img_doc = {
            "document_id": "doc-img-2",
            "filename": "photo.png",
            "type": "image",
            "content": base64.b64encode(_image_bytes("PNG")).decode("ascii"),
        }

        # Natural phrasing triggers edit intent
        for prompt in (
            'Can you append "Good afternoon." after "Hi!" ?',
            "Add 'Good afternoon.' at the end",
            "Change Hi! to Hello",
            "Fix the typos in this file",
            "Edit it to say Hello",
            "Do you mind replacing 'Hi!' with 'Hello'?",
        ):
            self.assertTrue(has_edit_intent(prompt, txt_doc), msg=f"Expected edit intent for: {prompt}")

        self.assertTrue(has_edit_intent("Is it possible to convert this to jpg?", img_doc))
        self.assertFalse(has_edit_intent("Explain how cropping works", img_doc))

        # Vague edit requests return format-aware clarification instead of falling back to chat LLM
        for vague in ("edit this file", "can you edit it?", "how can I edit this file?"):
            clarify_res = process_document_edit_request(vague, txt_doc)
            self.assertTrue(clarify_res["handled"])
            self.assertFalse(clarify_res["success"])
            self.assertIn("Test-texts.txt", clarify_res["reply"])
            self.assertIn("find-and-replace", clarify_res["reply"].lower())

        # Planner failure does not silently fall back to Q&A chat
        class FailingLLM:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._fail))

            def _fail(self, **_kwargs):
                raise RuntimeError("upstream error")

        err_res = process_document_edit_request("Make the wording more formal", txt_doc, llm_client=FailingLLM())
        self.assertTrue(err_res["handled"])
        self.assertFalse(err_res["success"])
        self.assertIn("Test-texts.txt", err_res["reply"])

    def test_follow_up_edit_without_reattaching_file_succeeds(self):
        doc = {
            "document_id": "doc-txt-followup",
            "filename": "Test-texts.txt",
            "type": "text",
            "mime_type": "text/plain",
            "content": "Hi!",
            "raw_content": b"Hi!",
        }
        initial_conv = {
            "_id": "conv-followup",
            "title": "Text Edit",
            "active_document_id": "doc-txt-followup",
        }
        updated_conv = {
            "_id": "conv-followup",
            "title": "Text Edit",
            "active_document_id": "doc-txt-followup",
            "messages": [
                {"role": "user", "content": "can you read what's in this file?"},
                {"role": "assistant", "content": 'Yep, the file just contains the text "Hi!".'},
                {"role": "user", "content": 'Can you append "Good afternoon." after "Hi!" ?'},
            ],
        }
        saved_gen = {
            "file_id": "gen-followup-1",
            "filename": "Test-texts_edited.txt",
            "mime_type": "text/plain; charset=utf-8",
            "type": "text",
            "size_bytes": 19,
            "preview_text": "Hi!\nGood afternoon.",
        }
        planner_reply = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"intent": "edit", "is_edit_request": true, "operations": [{"op": "append_text", "params": {"text": "Good afternoon."}}]}'
                    )
                )
            ]
        )

        with (
            patch.object(chatbot, "get_conversation", side_effect=[initial_conv, updated_conv]),
            patch.object(chatbot, "get_document", return_value=doc),
            patch.object(chatbot, "get_user_settings", return_value={"ai": {}, "memory": {"memory_enabled": False}}),
            patch.object(chatbot, "save_message"),
            patch.object(chatbot, "save_generated_file", return_value=saved_gen) as mock_save_gen,
            patch.object(chatbot, "_is_document_relevant") as mock_relevance,
            patch.object(chatbot.client.chat.completions, "create", return_value=planner_reply) as mock_create,
        ):
            res = chatbot.chat(
                "editor_test_user",
                "conv-followup",
                'Can you append "Good afternoon." after "Hi!" ?',
            )

        # Follow-up edit bypassed _is_document_relevant and produced edited file
        mock_relevance.assert_not_called()
        mock_save_gen.assert_called_once()
        self.assertEqual(res["generated_file"], saved_gen)
        self.assertIn("Test-texts_edited.txt", res["response"])
        self.assertEqual(mock_create.call_args.kwargs["reasoning_effort"], "low")
        self.assertEqual(mock_create.call_args.kwargs["max_tokens"], 800)

    def test_relevance_empty_content_fails_safe_and_validation_guards(self):
        # Empty reasoning output in _is_document_relevant fails safe to True
        empty_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=""))])
        with patch.object(chatbot.client.chat.completions, "create", return_value=empty_resp) as mock_rel:
            self.assertTrue(
                chatbot._is_document_relevant(
                    [{"role": "user", "content": "hi"}, {"role": "user", "content": "what's in it?"}],
                    doc_filename="notes.txt",
                    doc_type="text",
                )
            )
        self.assertEqual(mock_rel.call_args.kwargs["reasoning_effort"], "low")
        self.assertEqual(mock_rel.call_args.kwargs["max_tokens"], 80)

        # Validation guards bad LLM param types cleanly instead of crashing
        img_doc = {
            "filename": "pic.png",
            "type": "image",
            "content": base64.b64encode(_image_bytes("PNG")).decode("ascii"),
        }
        ok_ratio, msg_ratio = validate_edit_plan(
            {"is_edit_request": True, "operations": [{"op": "crop", "params": {"aspect_ratio": "square"}}]},
            img_doc,
        )
        self.assertFalse(ok_ratio)
        self.assertIn("aspect ratio", msg_ratio.lower())

        ok_width, msg_width = validate_edit_plan(
            {"is_edit_request": True, "operations": [{"op": "resize", "params": {"width": "800px"}}]},
            img_doc,
        )
        self.assertFalse(ok_width)
        self.assertIn("integer", msg_width.lower())

        # Multi-step CSV rename + sort validates, while bad deduplicate column fails cleanly
        csv_doc = {"filename": "sales.csv", "type": "text", "content": "name,amt\nA,1", "raw_content": b"name,amt\nA,1\n"}
        ok_csv, _ = validate_edit_plan(
            {
                "is_edit_request": True,
                "operations": [
                    {"op": "rename_column", "params": {"old_name": "amt", "new_name": "amount"}},
                    {"op": "sort_rows", "params": {"column": "amount", "descending": True}},
                ],
            },
            csv_doc,
        )
        self.assertTrue(ok_csv)

        ok_dedup, msg_dedup = validate_edit_plan(
            {"is_edit_request": True, "operations": [{"op": "deduplicate", "params": {"column": "missing_col"}}]},
            csv_doc,
        )
        self.assertFalse(ok_dedup)
        self.assertIn("missing_col", msg_dedup)

        # JSON ai_edit preserves top-level single-item array
        json_doc = {"filename": "arr.json", "type": "text", "content": '[{"a": 1}]', "raw_content": b'[{"a": 1}]'}

        class FakeArrayLLM:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
                self._replies = iter([
                    '{"intent": "edit", "is_edit_request": true, "operations": [{"op": "ai_edit", "params": {"instruction": "Set a to 2"}}]}',
                    '```json\n[{"a": 2}]\n```',
                ])

            def _create(self, **_kwargs):
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=next(self._replies)))])

        arr_res = process_document_edit_request("Update a to 2 in this JSON", json_doc, llm_client=FakeArrayLLM())
        self.assertTrue(arr_res["success"])
        self.assertEqual(json.loads(arr_res["output"]["bytes"]), [{"a": 2}])


if __name__ == "__main__":
    unittest.main()
