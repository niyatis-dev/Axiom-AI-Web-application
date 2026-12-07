"""Offline tests for Axiom Library backend APIs, database helpers, and access control."""

import base64
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bson.binary import Binary
from bson.objectid import ObjectId
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from backend.core import database
from backend.core.security import create_access_token
from backend.main import app
from backend.services import chatbot


def _png_bytes(size=(16, 16)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color=(30, 90, 150)).save(buf, format="PNG")
    return buf.getvalue()


class FakeCursor:
    def __init__(self, items):
        self._items = list(items)

    def sort(self, field, direction):
        reverse = direction < 0
        self._items.sort(
            key=lambda item: item.get(field) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=reverse,
        )
        return self

    def __iter__(self):
        return iter(self._items)


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def _matches(self, doc, query):
        for key, val in query.items():
            if key == "$or":
                if not any(self._matches(doc, sub) for sub in val):
                    return False
                continue

            if "." in key:
                parts = key.split(".")
                cur = doc
                found = False
                # Support matching inside messages.document.document_id
                if parts[0] == "messages" and isinstance(doc.get("messages"), list):
                    for msg in doc["messages"]:
                        target = msg
                        ok = True
                        for p in parts[1:]:
                            if isinstance(target, dict) and p in target:
                                target = target[p]
                            else:
                                ok = False
                                break
                        if ok and target == val:
                            found = True
                            break
                    if not found:
                        return False
                    continue
                for p in parts:
                    if isinstance(cur, dict) and p in cur:
                        cur = cur[p]
                    else:
                        cur = None
                        break
                if cur != val:
                    return False
                continue

            if isinstance(val, dict):
                if "$exists" in val:
                    exists = key in doc
                    if exists != bool(val["$exists"]):
                        return False
                    continue
            if doc.get(key) != val:
                return False
        return True

    def _project(self, doc, projection):
        if not projection:
            return dict(doc)
        if any(v == 0 for k, v in projection.items() if k != "_id"):
            out = dict(doc)
            for k, v in projection.items():
                if v == 0:
                    out.pop(k, None)
            return out
        out = {}
        if projection.get("_id", 1) != 0 and "_id" in doc:
            out["_id"] = doc["_id"]
        for k, v in projection.items():
            if v and k in doc:
                out[k] = doc[k]
        return out

    def insert_one(self, doc):
        stored = dict(doc)
        stored.setdefault("_id", ObjectId())
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    def find_one(self, query, projection=None):
        for doc in self.docs:
            if self._matches(doc, query):
                return self._project(doc, projection)
        return None

    def find(self, query, projection=None):
        matched = [self._project(doc, projection) for doc in self.docs if self._matches(doc, query)]
        return FakeCursor(matched)

    def update_one(self, query, update):
        for doc in self.docs:
            if self._matches(doc, query):
                if "$set" in update:
                    doc.update(update["$set"])
                if "$unset" in update:
                    for k in update["$unset"]:
                        doc.pop(k, None)
                return SimpleNamespace(matched_count=1, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)

    def update_many(self, query, update):
        count = 0
        for doc in self.docs:
            if self._matches(doc, query):
                if "$set" in update:
                    doc.update(update["$set"])
                if "$unset" in update:
                    for k in update["$unset"]:
                        doc.pop(k, None)
                count += 1
        return SimpleNamespace(matched_count=count, modified_count=count)

    def delete_one(self, query):
        for idx, doc in enumerate(self.docs):
            if self._matches(doc, query):
                self.docs.pop(idx)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)


class DatabaseLibraryHelperTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        self.conv1_id = ObjectId()
        self.conv2_id = ObjectId()
        self.other_conv_id = ObjectId()

        self.doc_legacy_id = ObjectId()
        self.doc_new_id = ObjectId()
        self.other_user_doc_id = ObjectId()

        png_b64 = base64.b64encode(_png_bytes()).decode("ascii")

        self.fake_docs = FakeCollection([
            {
                "_id": self.doc_legacy_id,
                "user_id": "alice",
                "filename": "notes.pdf",
                "mime_type": "application/pdf",
                "type": "text",
                "content": "Extracted notes",
                "raw_content": Binary(b"%PDF-1.4 sample bytes"),
                "created_at": self.now - timedelta(hours=2),
            },
            {
                "_id": self.doc_new_id,
                "user_id": "alice",
                "filename": "chart.png",
                "mime_type": "image/png",
                "type": "image",
                "content": png_b64,
                "size_bytes": len(_png_bytes()),
                "source_conversation_id": str(self.conv2_id),
                "created_at": self.now,
            },
            {
                "_id": self.other_user_doc_id,
                "user_id": "bob",
                "filename": "secret.txt",
                "mime_type": "text/plain",
                "type": "text",
                "content": "Bob's private file",
                "size_bytes": 19,
                "created_at": self.now,
            },
        ])

        self.fake_convs = FakeCollection([
            {
                "_id": self.conv1_id,
                "user_id": "alice",
                "title": "Q4 Review",
                "created_at": self.now - timedelta(hours=3),
                "updated_at": self.now - timedelta(hours=2),
                "active_document_id": str(self.doc_legacy_id),
                "messages": [
                    {
                        "role": "user",
                        "content": "Summarize this",
                        "document": {
                            "document_id": str(self.doc_legacy_id),
                            "filename": "notes.pdf",
                            "type": "text",
                        },
                    }
                ],
            },
            {
                "_id": self.conv2_id,
                "user_id": "alice",
                "title": "Architecture Diagram",
                "created_at": self.now - timedelta(hours=1),
                "updated_at": self.now,
                "active_document_id": str(self.doc_new_id),
                "messages": [],
            },
            {
                "_id": self.other_conv_id,
                "user_id": "bob",
                "title": "Bob Chat",
                "created_at": self.now,
                "updated_at": self.now,
                "messages": [],
            },
        ])

    def test_get_user_documents_scopes_to_owner_and_resolves_conversations(self):
        with (
            patch.object(database, "document_collection", self.fake_docs),
            patch.object(database, "conversation_collection", self.fake_convs),
        ):
            alice_docs = database.get_user_documents("alice")

        self.assertEqual(len(alice_docs), 2)
        # Newest first
        self.assertEqual(alice_docs[0]["document_id"], str(self.doc_new_id))
        self.assertEqual(alice_docs[0]["source_conversation"], {
            "conversation_id": str(self.conv2_id),
            "title": "Architecture Diagram",
        })
        # Legacy record gets fallback size_bytes and conversation link from messages
        self.assertEqual(alice_docs[1]["document_id"], str(self.doc_legacy_id))
        self.assertEqual(alice_docs[1]["size_bytes"], len(b"%PDF-1.4 sample bytes"))
        self.assertEqual(alice_docs[1]["source_conversation"], {
            "conversation_id": str(self.conv1_id),
            "title": "Q4 Review",
        })

    def test_set_document_source_conversation_if_unset_preserves_original(self):
        with patch.object(database, "document_collection", self.fake_docs):
            # Legacy doc has no source_conversation_id yet -> gets conv1
            updated = database.set_document_source_conversation_if_unset(
                str(self.doc_legacy_id), str(self.conv1_id), "alice"
            )
            self.assertTrue(updated)
            # Reusing in conv2 does not overwrite original source_conversation_id
            second = database.set_document_source_conversation_if_unset(
                str(self.doc_legacy_id), str(self.conv2_id), "alice"
            )
            self.assertFalse(second)
            stored = self.fake_docs.find_one({"_id": self.doc_legacy_id})
            self.assertEqual(stored["source_conversation_id"], str(self.conv1_id))

    def test_delete_document_enforces_owner_and_clears_active_doc_preserving_messages(self):
        with (
            patch.object(database, "document_collection", self.fake_docs),
            patch.object(database, "conversation_collection", self.fake_convs),
        ):
            # Bob cannot delete Alice's document
            self.assertFalse(database.delete_document(str(self.doc_legacy_id), "bob"))
            self.assertIsNotNone(self.fake_docs.find_one({"_id": self.doc_legacy_id}))

            # Alice can delete her own document
            self.assertTrue(database.delete_document(str(self.doc_legacy_id), "alice"))
            self.assertIsNone(self.fake_docs.find_one({"_id": self.doc_legacy_id}))

            # active_document_id cleared, but chat messages remain preserved
            conv = self.fake_convs.find_one({"_id": self.conv1_id})
            self.assertNotIn("active_document_id", conv)
            self.assertEqual(len(conv["messages"]), 1)
            self.assertEqual(conv["messages"][0]["document"]["filename"], "notes.pdf")


class LibraryRoutesTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.alice_token = create_access_token({"sub": "alice"})
        self.bob_token = create_access_token({"sub": "bob"})
        self.alice_headers = {"Authorization": f"Bearer {self.alice_token}"}
        self.bob_headers = {"Authorization": f"Bearer {self.bob_token}"}

    def test_list_documents_requires_auth_and_supports_filters(self):
        unauth = self.client.get("/documents")
        self.assertEqual(unauth.status_code, 401)

        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        docs = [
            {
                "document_id": "doc-1",
                "filename": "roadmap.pdf",
                "type": "text",
                "mime_type": "application/pdf",
                "size_bytes": 2048,
                "created_at": now,
                "source_conversation": {"conversation_id": "c1", "title": "Product Planning"},
            },
            {
                "document_id": "doc-2",
                "filename": "wireframe.png",
                "type": "image",
                "mime_type": "image/png",
                "size_bytes": 4096,
                "created_at": now - timedelta(days=1),
                "source_conversation": {"conversation_id": "c2", "title": "UI Design"},
            },
        ]

        with patch("backend.routes.documents.get_user_documents", return_value=docs) as mock_list:
            res_all = self.client.get("/documents", headers=self.alice_headers)
            self.assertEqual(res_all.status_code, 200)
            mock_list.assert_called_once_with("alice")
            body = res_all.json()
            self.assertEqual(len(body), 2)
            self.assertEqual(body[0]["file_type"], "PDF")
            self.assertEqual(body[1]["file_type"], "PNG")
            self.assertEqual(body[0]["source_conversation"]["title"], "Product Planning")

            res_img = self.client.get("/documents?type=image", headers=self.alice_headers)
            self.assertEqual(res_img.status_code, 200)
            self.assertEqual([d["document_id"] for d in res_img.json()], ["doc-2"])

            res_q = self.client.get("/documents?q=planning", headers=self.alice_headers)
            self.assertEqual(res_q.status_code, 200)
            self.assertEqual([d["document_id"] for d in res_q.json()], ["doc-1"])

            res_bad = self.client.get("/documents?type=executable", headers=self.alice_headers)
            self.assertEqual(res_bad.status_code, 400)

    def test_detail_preview_download_and_delete_access_control(self):
        raw_pdf = b"%PDF-1.4 mock pdf content"
        stored_text_doc = {
            "document_id": "doc-txt-9",
            "user_id": "alice",
            "filename": "spec.pdf",
            "type": "text",
            "mime_type": "application/pdf",
            "content": "Extracted specification text",
            "raw_content": Binary(raw_pdf),
            "size_bytes": len(raw_pdf),
            "created_at": datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc),
        }

        def scoped_get(doc_id, user_id=None):
            if doc_id == "doc-txt-9" and user_id == "alice":
                return dict(stored_text_doc)
            return None

        with (
            patch("backend.routes.documents.get_document", side_effect=scoped_get),
            patch(
                "backend.routes.documents.resolve_document_source_conversation",
                return_value={"conversation_id": "conv-1", "title": "Spec Review"},
            ),
        ):
            # Owner preview succeeds
            pv = self.client.get("/documents/doc-txt-9/preview", headers=self.alice_headers)
            self.assertEqual(pv.status_code, 200)
            pv_json = pv.json()
            self.assertEqual(pv_json["filename"], "spec.pdf")
            self.assertEqual(pv_json["file_type"], "PDF")
            self.assertEqual(pv_json["preview_text"], "Extracted specification text")
            self.assertTrue(pv_json["has_exact_original"])
            self.assertEqual(pv_json["source_conversation"]["title"], "Spec Review")

            # Other user blocked with 404
            pv_bob = self.client.get("/documents/doc-txt-9/preview", headers=self.bob_headers)
            self.assertEqual(pv_bob.status_code, 404)

            # Owner download returns exact raw bytes
            dl = self.client.get("/documents/doc-txt-9/download", headers=self.alice_headers)
            self.assertEqual(dl.status_code, 200)
            self.assertEqual(dl.content, raw_pdf)
            self.assertIn('attachment; filename="spec.pdf"', dl.headers["content-disposition"])

            # Inline mode
            dl_inline = self.client.get(
                "/documents/doc-txt-9/download?inline=true",
                headers=self.alice_headers,
            )
            self.assertEqual(dl_inline.status_code, 200)
            self.assertIn('inline; filename="spec.pdf"', dl_inline.headers["content-disposition"])

            # Other user cannot download
            dl_bob = self.client.get("/documents/doc-txt-9/download", headers=self.bob_headers)
            self.assertEqual(dl_bob.status_code, 404)

        # Delete tests
        with patch("backend.routes.documents.delete_document", side_effect=lambda d, user_id: user_id == "alice") as mock_del:
            del_bob = self.client.delete("/documents/doc-txt-9", headers=self.bob_headers)
            self.assertEqual(del_bob.status_code, 404)

            del_alice = self.client.delete("/documents/doc-txt-9", headers=self.alice_headers)
            self.assertEqual(del_alice.status_code, 200)
            mock_del.assert_any_call("doc-txt-9", user_id="alice")

    def test_upload_associates_owned_conversation_and_rejects_foreign_conversation(self):
        png_data = _png_bytes()
        with (
            patch("backend.routes.documents.get_conversation", return_value=None),
        ):
            bad_res = self.client.post(
                "/documents/upload",
                headers=self.alice_headers,
                data={"conversation_id": "foreign-conv"},
                files={"file": ("shot.png", png_data, "image/png")},
            )
            self.assertEqual(bad_res.status_code, 404)

        with (
            patch(
                "backend.routes.documents.get_conversation",
                return_value={"conversation_id": "conv-own", "title": "Own"},
            ),
            patch(
                "backend.routes.documents.save_document",
                return_value={
                    "document_id": "doc-img-new",
                    "filename": "shot.png",
                    "type": "image",
                    "mime_type": "image/png",
                },
            ) as mock_save,
        ):
            ok_res = self.client.post(
                "/documents/upload",
                headers=self.alice_headers,
                data={"conversation_id": "conv-own"},
                files={"file": ("shot.png", png_data, "image/png")},
            )
            self.assertEqual(ok_res.status_code, 201)
            self.assertEqual(mock_save.call_args.kwargs["source_conversation_id"], "conv-own")


class LibraryChatReferenceTests(unittest.TestCase):
    def test_cannot_reference_foreign_library_document_in_chat(self):
        with (
            patch.object(chatbot, "get_conversation", return_value={"_id": "conv-1", "title": "New Chat"}),
            patch.object(chatbot, "get_document", return_value=None),
            patch.object(chatbot, "update_conversation_active_document") as mock_update,
        ):
            with self.assertRaises(HTTPException) as ctx:
                chatbot.chat("bob", "conv-1", "Summarize this", document_id="alice-doc-1")
            self.assertEqual(ctx.exception.status_code, 404)
            mock_update.assert_not_called()

    def test_reference_library_document_in_new_conversation(self):
        doc = {
            "document_id": "doc-lib-1",
            "filename": "notes.txt",
            "type": "text",
            "mime_type": "text/plain",
            "content": "Quarterly target is 120 units.",
        }
        new_conv = {"_id": "conv-new-1", "title": "New Chat"}
        updated_conv = {
            "_id": "conv-new-1",
            "title": "New Chat",
            "messages": [{"role": "user", "content": "What is the target?"}],
        }
        llm_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="The target is 120 units."))]
        )

        with (
            patch.object(chatbot, "create_conversation", return_value=new_conv),
            patch.object(chatbot, "get_conversation", return_value=updated_conv),
            patch.object(chatbot, "get_document", return_value=doc),
            patch.object(chatbot, "update_conversation_active_document") as mock_active,
            patch.object(chatbot, "set_document_source_conversation_if_unset") as mock_src,
            patch.object(chatbot, "save_message") as mock_save_msg,
            patch.object(chatbot, "rename_conversation"),
            patch.object(chatbot, "generate_conversation_title", return_value="Quarterly Target"),
            patch.object(chatbot, "get_user_settings", return_value={"ai": {}, "memory": {"memory_enabled": False}}),
            patch.object(chatbot, "detect_tools", return_value=[]),
            patch.object(chatbot.client.chat.completions, "create", return_value=llm_resp),
        ):
            res = chatbot.chat(
                user_id="alice",
                conversation_id=None,
                message="What is the target?",
                document_id="doc-lib-1",
            )

        self.assertEqual(res["conversation_id"], "conv-new-1")
        self.assertEqual(res["response"], "The target is 120 units.")
        mock_active.assert_called_once_with("conv-new-1", "doc-lib-1", "alice")
        mock_src.assert_called_once_with("doc-lib-1", "conv-new-1", "alice")
        first_save = mock_save_msg.call_args_list[0]
        self.assertEqual(first_save.kwargs["document"]["document_id"], "doc-lib-1")


if __name__ == "__main__":
    unittest.main()

