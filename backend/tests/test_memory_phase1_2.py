"""Offline unit tests for Memory Architecture Phase 1 and Phase 2."""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bson import ObjectId

from backend.core import memory, memory_operations
from backend.routes import memories as memories_route
from backend.services import chatbot


class FakeEmbedding:
    def __init__(self, values):
        self._values = values

    def tolist(self):
        return list(self._values)


class MemoryNormalizationAndSaveTests(unittest.TestCase):
    def test_normalize_key_and_category(self):
        self.assertEqual(memory.normalize_key("Skills"), "skill")
        self.assertEqual(memory.normalize_key("Coding Style"), "coding_style")
        self.assertEqual(memory.normalize_key("response-styles"), "response_style")
        self.assertEqual(memory.normalize_key("address"), "address")
        self.assertEqual(memory.normalize_key(""), "")

        self.assertEqual(memory.normalize_category("instruction"), "instruction")
        self.assertEqual(memory.normalize_category("behavioral"), "instruction")
        self.assertEqual(memory.normalize_category("Important Personal Facts"), "personal")
        self.assertEqual(memory.normalize_category("unknown_cat"), "other")

    def test_save_memory_persists_normalized_key_and_deduplicates(self):
        fake_collection = MagicMock()
        fake_collection.find.return_value = [
            {"_id": ObjectId(), "key": "Skills", "memory": "Python"}
        ]

        with (
            patch.object(memory, "memory_collection", fake_collection),
            patch.object(memory, "create_embedding", return_value=FakeEmbedding([0.1, 0.2])) as embed,
        ):
            # Exact match against legacy unnormalized "Skills" key skips insert and embedding
            dup_result = memory.save_memory(
                "alice",
                {"memory": "python", "category": "skill", "key": "skills", "memory_type": "multi_value"},
            )
            self.assertIsNone(dup_result)
            embed.assert_not_called()
            fake_collection.insert_one.assert_not_called()

            # Distinct value inserts with normalized key "skill"
            fake_collection.insert_one.return_value = SimpleNamespace(inserted_id=ObjectId())
            saved_id = memory.save_memory(
                "alice",
                {"memory": "FastAPI", "category": "skill", "key": "Skills", "memory_type": "multi_value"},
            )
            self.assertIsNotNone(saved_id)
            inserted_doc = fake_collection.insert_one.call_args[0][0]
            self.assertEqual(inserted_doc["key"], "skill")
            self.assertEqual(inserted_doc["category"], "skill")
            self.assertEqual(inserted_doc["embedding"], [0.1, 0.2])

    def test_save_memory_single_value_deactivates_legacy_unnormalized_keys(self):
        old_id = ObjectId()
        new_id = ObjectId()
        fake_collection = MagicMock()
        fake_collection.find.return_value = [
            {"_id": old_id, "key": "Preferred Languages", "memory": "JavaScript"}
        ]
        fake_collection.insert_one.return_value = SimpleNamespace(inserted_id=new_id)

        with (
            patch.object(memory, "memory_collection", fake_collection),
            patch.object(memory, "create_embedding", return_value=FakeEmbedding([0.3, 0.4])),
        ):
            saved_id = memory.save_memory(
                "alice",
                {
                    "memory": "Python",
                    "category": "preference",
                    "key": "preferred_language",
                    "memory_type": "single_value",
                },
            )

        self.assertEqual(saved_id, str(new_id))
        fake_collection.update_many.assert_called_once()
        deact_filter = fake_collection.update_many.call_args[0][0]
        self.assertEqual(deact_filter, {"_id": {"$in": [old_id]}})

    def test_search_memories_uses_limit_5_cross_category_and_score_threshold(self):
        fake_collection = MagicMock()
        fake_collection.aggregate.return_value = [
            {"memory": "Works in backend", "category": "profession", "key": "job", "score": 0.82},
            {"memory": "Unrelated low score", "category": "hobby", "key": "hobby", "score": 0.41},
        ]

        with (
            patch.object(memory, "memory_collection", fake_collection),
            patch.object(memory, "create_embedding", return_value=FakeEmbedding([0.5, 0.6])),
        ):
            results = memory.search_memories("alice", "help me debug API")

        pipeline = fake_collection.aggregate.call_args[0][0]
        vs = pipeline[0]["$vectorSearch"]
        self.assertEqual(vs["limit"], 5)
        self.assertEqual(vs["filter"], {"user_id": "alice", "active": True})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["memory"], "Works in backend")


class MemoryOperationsTests(unittest.TestCase):
    def test_update_memory_enforces_user_scope_and_validation(self):
        mem_id = str(ObjectId())
        fake_collection = MagicMock()
        fake_collection.update_one.return_value = SimpleNamespace(matched_count=0)

        with (
            patch.object(memory_operations, "memory_collection", fake_collection),
            patch.object(memory_operations, "create_embedding", return_value=FakeEmbedding([0.9])),
        ):
            # Wrong owner -> None
            res = memory_operations.update_memory("bob", mem_id, {"memory": "Updated"})
            self.assertIsNone(res)
            query = fake_collection.update_one.call_args[0][0]
            self.assertEqual(query["user_id"], "bob")

            # Invalid category raises ValueError
            with self.assertRaises(ValueError):
                memory_operations.update_memory("alice", mem_id, {"category": "invalid_cat"})

            # Valid update normalizes key and recomputes embedding
            fake_collection.update_one.return_value = SimpleNamespace(matched_count=1)
            fake_collection.find_one.return_value = {
                "_id": ObjectId(mem_id),
                "user_id": "alice",
                "memory": "Always use type hints",
                "key": "python_style",
                "category": "instruction",
            }
            updated = memory_operations.update_memory(
                "alice",
                mem_id,
                {"memory": "Always use type hints", "key": "Python Styles", "category": "instruction"},
            )
            self.assertEqual(updated["memory_id"], mem_id)
            set_payload = fake_collection.update_one.call_args[0][1]["$set"]
            self.assertEqual(set_payload["key"], "python_style")
            self.assertEqual(set_payload["embedding"], [0.9])

    def test_delete_memory_and_all_scoped_by_user(self):
        mem_id = str(ObjectId())
        fake_collection = MagicMock()
        fake_collection.delete_one.return_value = SimpleNamespace(deleted_count=1)
        fake_collection.delete_many.return_value = SimpleNamespace(deleted_count=3)

        with patch.object(memory_operations, "memory_collection", fake_collection):
            self.assertTrue(memory_operations.delete_memory("alice", mem_id))
            self.assertEqual(fake_collection.delete_one.call_args[0][0]["user_id"], "alice")
            self.assertEqual(memory_operations.delete_all_memories("alice"), 3)
            self.assertEqual(fake_collection.delete_many.call_args[0][0], {"user_id": "alice"})


class ChatbotMemoryEnrichmentAndPromptTests(unittest.TestCase):
    def test_memory_settings_gating_matrix(self):
        with (
            patch.object(chatbot, "extract_memory") as mock_extract,
            patch.object(chatbot, "save_memory") as mock_save,
            patch.object(chatbot, "get_active_memories", return_value=[{"category": "instruction", "key": "style", "memory": "Be concise"}]) as mock_active,
            patch.object(chatbot, "search_memories", return_value=[{"category": "profession", "key": "role", "memory": "Backend Engineer"}]) as mock_search,
        ):
            # 1. memory_enabled=False disables both write and read
            res_off = chatbot._memory_enrichment("alice", "Hello", False, False, allow_long_term_memory=True)
            self.assertEqual(res_off, [])
            mock_extract.assert_not_called()
            mock_active.assert_not_called()
            mock_search.assert_not_called()

            # 2. memory_enabled=True, allow_long_term_memory=False skips extraction/saving, still retrieves
            res_read_only = chatbot._memory_enrichment("alice", "Explain DNS", True, False, allow_long_term_memory=False)
            self.assertEqual(len(res_read_only), 2)
            mock_extract.assert_not_called()
            mock_save.assert_not_called()
            mock_active.assert_called_once_with("alice", category="instruction")
            mock_search.assert_called_once_with("alice", "Explain DNS", category=None, limit=5)

            # 3. Both enabled extracts, saves, and retrieves both lanes
            mock_extract.return_value = {"memory": "Uses Python", "category": "skill", "key": "lang", "memory_type": "multi_value", "confidence": 0.9}
            res_both = chatbot._memory_enrichment("alice", "I use Python", True, False, allow_long_term_memory=True)
            self.assertEqual(len(res_both), 2)
            mock_extract.assert_called_once_with("I use Python")
            mock_save.assert_called_once()

    def test_vector_search_failure_still_returns_standing_instructions(self):
        with (
            patch.object(chatbot, "extract_memory", return_value={"memory": None}),
            patch.object(chatbot, "get_active_memories", return_value=[{"category": "instruction", "key": "tone", "memory": "No emojis"}]),
            patch.object(chatbot, "search_memories", side_effect=RuntimeError("Atlas index missing")),
        ):
            res = chatbot._memory_enrichment("alice", "How does TCP work?", True, False, allow_long_term_memory=True)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["memory"], "No emojis")

    def test_budget_enforcement_and_deduplication(self):
        long_instructions = [
            {"category": "instruction", "key": f"rule_{i}", "memory": "X" * 500}
            for i in range(5)
        ]
        semantic = [
            {"category": "instruction", "key": "rule_0", "memory": "X" * 500},  # duplicate
            {"category": "profession", "key": "job", "memory": "Software Engineer"},
        ]
        selected = chatbot._select_memories_within_budget(long_instructions, semantic)
        total_tokens = sum(chatbot._estimate_tokens(chatbot._format_memory_line(m)) for m in selected)
        self.assertLessEqual(total_tokens, chatbot.TOTAL_MEMORY_TOKEN_BUDGET)
        self.assertTrue(any(m["memory"] == "Software Engineer" for m in selected))

    def test_chat_injects_personality_instructions_and_priority_rules(self):
        conv = {
            "_id": "conv-1",
            "title": "Existing Chat",
            "messages": [{"role": "user", "content": "How does DNS work?"}],
        }
        llm_response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="DNS maps names to IPs."))]
        )

        with (
            patch.object(chatbot, "get_conversation", side_effect=[conv, conv]),
            patch.object(chatbot, "save_message"),
            patch.object(chatbot, "get_user_settings", return_value={"ai": {"personality": "professional"}, "memory": {}}),
            patch.object(chatbot, "extract_memory", return_value={"memory": None}),
            patch.object(
                chatbot,
                "get_active_memories",
                return_value=[{"category": "instruction", "key": "format", "memory": "Use bullet points"}],
            ),
            patch.object(
                chatbot,
                "search_memories",
                return_value=[{"category": "skill", "key": "lang", "memory": "Prefers Python"}],
            ),
            patch.object(chatbot, "detect_tools", return_value=[]),
            patch.object(chatbot.client.chat.completions, "create", return_value=llm_response) as create,
        ):
            result = chatbot.chat("alice", "conv-1", "How does DNS work?")

        self.assertEqual(result["response"], "DNS maps names to IPs.")
        system_prompt = create.call_args.kwargs["messages"][0]["content"]
        self.assertIn("- Personality: professional", system_prompt)
        self.assertIn("PERSISTENT USER INSTRUCTIONS", system_prompt)
        self.assertIn("Use bullet points", system_prompt)
        self.assertIn("Prefers Python", system_prompt)
        self.assertIn("4. Persistent user instructions", system_prompt)


class MemoriesRouteCategoryTests(unittest.TestCase):
    def test_instruction_category_allowed_on_memories_route(self):
        with patch.object(memories_route, "get_active_memories", return_value=[]) as mock_get:
            res = memories_route.list_active_memories(category="instruction", username="alice")
        self.assertEqual(res, [])
        mock_get.assert_called_once_with("alice", "instruction")


if __name__ == "__main__":
    unittest.main()
