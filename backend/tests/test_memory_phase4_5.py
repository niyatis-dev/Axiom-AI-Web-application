"""Offline unit tests for Phase 4 (extraction & backgrounding) and Phase 5 (CRUD & auth sync)."""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bson import ObjectId
from fastapi import BackgroundTasks, HTTPException

from backend.core import memory_extractor
from backend.routes import auth as auth_route
from backend.routes import chat as chat_route
from backend.routes import memories as memories_route
from backend.services import chatbot


class MemoryExtractorPhase4Tests(unittest.TestCase):
    def test_extract_memory_parses_multi_item_instructions_and_context(self):
        payload = (
            '```json\n'
            '{"memories": ['
            '{"memory": "Always use Python examples", "category": "instruction", "key": "code_language", "memory_type": "single_value", "confidence": 0.95},'
            '{"memory": "Works as a backend engineer", "category": "profession", "key": "job", "memory_type": "single_value", "confidence": 0.9}'
            ']}\n```'
        )
        llm_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=payload))])
        context = [
            {"role": "user", "content": "Can you explain decorators?"},
            {"role": "assistant", "content": "Sure, here is a quick overview."},
        ]

        with patch.object(memory_extractor.client.chat.completions, "create", return_value=llm_resp) as create:
            items = memory_extractor.extract_memory(
                "Yes, always use Python examples for me. I work as a backend engineer.",
                context=context,
            )

        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["category"], "instruction")
        self.assertEqual(items[1]["category"], "profession")
        user_msg = create.call_args.kwargs["messages"][1]["content"]
        self.assertIn("Recent Context:", user_msg)
        self.assertIn("Can you explain decorators?", user_msg)

    def test_extract_memory_handles_invalid_json_gracefully(self):
        llm_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not json"))])
        with patch.object(memory_extractor.client.chat.completions, "create", return_value=llm_resp):
            items = memory_extractor.extract_memory("hello")
        self.assertEqual(items, [])


class BackgroundExtractionAndConfidenceTests(unittest.TestCase):
    def test_confidence_threshold_filters_low_confidence_items(self):
        extracted = [
            {"memory": "Low confidence guess", "category": "preference", "key": "guess", "confidence": 0.4},
            {"memory": "Always respond concisely", "category": "instruction", "key": "verbosity", "confidence": 0.92},
        ]
        with (
            patch.object(chatbot, "extract_memory", return_value=extracted),
            patch.object(chatbot, "save_memory", return_value="mem-1") as mock_save,
        ):
            saved = chatbot.extract_and_save_memories("alice", "Keep it concise")

        self.assertEqual(saved, ["mem-1"])
        mock_save.assert_called_once()
        self.assertEqual(mock_save.call_args[0][1]["memory"], "Always respond concisely")

    def test_chat_defers_extraction_to_background_tasks_when_provided(self):
        conv = {
            "_id": "conv-bg",
            "title": "Background Test",
            "messages": [{"role": "user", "content": "Always use bullet points"}],
        }
        llm_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="- Done"))])
        bg = BackgroundTasks()

        with (
            patch.object(chatbot, "get_conversation", side_effect=[conv, conv]),
            patch.object(chatbot, "save_message"),
            patch.object(chatbot, "get_user_settings", return_value={"ai": {}, "memory": {"memory_enabled": True, "allow_long_term_memory": True}}),
            patch.object(chatbot, "extract_memory") as mock_extract,
            patch.object(chatbot, "get_active_memories", return_value=[]),
            patch.object(chatbot, "search_memories", return_value=[]),
            patch.object(chatbot, "detect_tools", return_value=[]),
            patch.object(chatbot.client.chat.completions, "create", return_value=llm_resp),
        ):
            res = chatbot.chat("alice", "conv-bg", "Always use bullet points", background_tasks=bg)

        self.assertEqual(res["response"], "- Done")
        mock_extract.assert_not_called()
        self.assertEqual(len(bg.tasks), 1)
        self.assertIs(bg.tasks[0].func, chatbot.extract_and_save_memories)

    def test_chat_routes_pass_background_tasks(self):
        bg = BackgroundTasks()
        with patch.object(chat_route, "chat", return_value={"response": "ok", "conversation_id": "c1", "title": "T"}) as mock_chat:
            chat_route.chat_endpoint(
                chat_route.ChatRequest(conversation_id="c1", message="hi"),
                background_tasks=bg,
                username="alice",
            )
        self.assertIs(mock_chat.call_args.kwargs["background_tasks"], bg)


class MemoriesCrudRouteTests(unittest.TestCase):
    def test_create_memory_validation_duplicate_and_success(self):
        with self.assertRaises(HTTPException) as empty_exc:
            memories_route.create_user_memory(
                memories_route.CreateMemoryRequest(memory="   ", category="instruction"),
                username="alice",
            )
        self.assertEqual(empty_exc.exception.status_code, 400)

        with self.assertRaises(HTTPException) as cat_exc:
            memories_route.create_user_memory(
                memories_route.CreateMemoryRequest(memory="Rule", category="bogus"),
                username="alice",
            )
        self.assertEqual(cat_exc.exception.status_code, 400)

        with patch.object(memories_route, "save_memory", return_value=None):
            with self.assertRaises(HTTPException) as dup_exc:
                memories_route.create_user_memory(
                    memories_route.CreateMemoryRequest(memory="No emojis", category="instruction"),
                    username="alice",
                )
            self.assertEqual(dup_exc.exception.status_code, 409)

        created_doc = {
            "memory_id": "m1",
            "memory": "No emojis",
            "category": "instruction",
            "key": "no_emoji",
        }
        with (
            patch.object(memories_route, "save_memory", return_value="m1"),
            patch.object(memories_route, "get_memory", return_value=created_doc),
        ):
            res = memories_route.create_user_memory(
                memories_route.CreateMemoryRequest(memory="No emojis", category="instruction"),
                username="alice",
            )
        self.assertEqual(res["memory_id"], "m1")

    def test_patch_and_delete_memory_endpoints(self):
        with self.assertRaises(HTTPException) as empty_patch:
            memories_route.edit_user_memory("m1", memories_route.UpdateMemoryRequest(), username="alice")
        self.assertEqual(empty_patch.exception.status_code, 400)

        with patch.object(memories_route, "update_memory", return_value=None):
            with self.assertRaises(HTTPException) as not_found:
                memories_route.edit_user_memory("m1", memories_route.UpdateMemoryRequest(memory="New"), username="alice")
            self.assertEqual(not_found.exception.status_code, 404)

        with patch.object(memories_route, "update_memory", return_value={"memory_id": "m1", "memory": "New"}):
            updated = memories_route.edit_user_memory("m1", memories_route.UpdateMemoryRequest(memory="New"), username="alice")
        self.assertEqual(updated["memory"], "New")

        with patch.object(memories_route, "delete_memory", return_value=False):
            with self.assertRaises(HTTPException) as del_missing:
                memories_route.remove_user_memory("m1", username="alice")
            self.assertEqual(del_missing.exception.status_code, 404)

        with patch.object(memories_route, "delete_memory", return_value=True):
            deleted = memories_route.remove_user_memory("m1", username="alice")
        self.assertEqual(deleted["memory_id"], "m1")

        with patch.object(memories_route, "delete_all_memories", return_value=4):
            cleared = memories_route.clear_user_memories(username="alice")
        self.assertEqual(cleared["deleted_count"], 4)


class AuthDocumentRenameSyncTests(unittest.TestCase):
    def test_username_change_updates_documents_collection(self):
        users = MagicMock()
        convs = MagicMock()
        docs = MagicMock()
        mems = MagicMock()
        settings = MagicMock()

        users.find_one.side_effect = [
            {"_id": ObjectId(), "username": "old_user"},
            None,
            {"_id": ObjectId(), "username": "new_user"},
        ]

        with (
            patch.object(auth_route, "users_collection", users),
            patch.object(auth_route, "conversation_collection", convs),
            patch.object(auth_route, "document_collection", docs),
            patch.object(auth_route, "memory_collection", mems),
            patch.object(auth_route, "settings_collection", settings),
            patch.object(auth_route, "create_access_token", return_value="tok"),
        ):
            res = auth_route.update_me(
                auth_route.ProfileUpdateRequest(username="new_user"),
                username="old_user",
            )

        self.assertEqual(res["access_token"], "tok")
        docs.update_many.assert_called_once_with(
            {"user_id": "old_user"},
            {"$set": {"user_id": "new_user"}},
        )


if __name__ == "__main__":
    unittest.main()
