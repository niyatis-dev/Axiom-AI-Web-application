"""Offline unit tests for Phase 3 token-aware context packing and history expansion."""

from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from bson import ObjectId

from backend.core import agent_router, database
from backend.services import chatbot


class DatabaseSliceTests(unittest.TestCase):
    def test_get_conversation_uses_slice_projection_when_limit_set(self):
        fake_collection = MagicMock()
        oid = ObjectId()
        fake_collection.find_one.return_value = {"_id": oid, "messages": []}

        with patch.object(database, "conversation_collection", fake_collection):
            doc = database.get_conversation(str(oid), user_id="alice", message_limit=100)
            self.assertEqual(doc["conversation_id"], str(oid))
            self.assertEqual(
                fake_collection.find_one.call_args[0][1],
                {"messages": {"$slice": -100}},
            )

            database.get_conversation(str(oid), user_id="alice")
            self.assertIsNone(fake_collection.find_one.call_args[0][1])


class TokenAwarePackingTests(unittest.TestCase):
    def test_packs_up_to_100_short_messages_beyond_old_10_limit(self):
        messages = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"Message {i}"}
            for i in range(120)
        ]
        packed = chatbot._pack_conversation_history(messages, history_budget=5000, max_messages=100)
        self.assertEqual(len(packed), 100)
        self.assertEqual(packed[0]["content"], "Message 20")
        self.assertEqual(packed[-1]["content"], "Message 119")

    def test_packing_respects_token_budget_contiguously_and_keeps_latest(self):
        messages = [
            {"role": "user", "content": "A" * 400},      # ~104 tokens (oldest)
            {"role": "assistant", "content": "B" * 400}, # ~104 tokens
            {"role": "user", "content": "C" * 80},       # ~24 tokens
            {"role": "assistant", "content": "D" * 80},  # ~24 tokens
            {"role": "user", "content": "Latest question"},
        ]
        # Budget fits Latest + D + C (~60-80 tokens), not B
        packed = chatbot._pack_conversation_history(messages, history_budget=70)
        self.assertEqual([m["content"] for m in packed], ["C" * 80, "D" * 80, "Latest question"])

        # Zero budget still retains the latest turn
        packed_zero = chatbot._pack_conversation_history(messages, history_budget=0)
        self.assertEqual([m["content"] for m in packed_zero], ["Latest question"])

    def test_chat_caps_oversized_text_document_and_packs_more_than_10_turns(self):
        history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i}"}
            for i in range(30)
        ]
        conv = {
            "_id": "conv-30",
            "title": "Long Thread",
            "active_document_id": "doc-big",
            "messages": history,
        }
        huge_doc = {
            "document_id": "doc-big",
            "filename": "big.txt",
            "type": "text",
            "content": "Z" * 40000,  # ~10,000 tokens > MAX_TEXT_DOC_TOKENS (4,000)
        }
        llm_response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Done."))]
        )

        with (
            patch.object(chatbot, "get_conversation", side_effect=[conv, conv]),
            patch.object(chatbot, "save_message"),
            patch.object(chatbot, "get_user_settings", return_value={"ai": {}, "memory": {"memory_enabled": False}}),
            patch.object(chatbot, "_is_document_relevant", return_value=True),
            patch.object(chatbot, "get_document", return_value=huge_doc),
            patch.object(chatbot, "detect_tools", return_value=[]),
            patch.object(chatbot.client.chat.completions, "create", return_value=llm_response) as create,
        ):
            res = chatbot.chat("alice", "conv-30", "Turn 29")

        self.assertEqual(res["response"], "Done.")
        sent_messages = create.call_args.kwargs["messages"]
        # 1 master system + >10 packed turns + 1 active text doc system message
        history_msgs = [m for m in sent_messages if m["role"] in ("user", "assistant")]
        self.assertEqual(len(history_msgs), 30)
        doc_msg = sent_messages[-1]["content"]
        self.assertIn("[Truncated to fit context budget]", doc_msg)
        self.assertLessEqual(chatbot._estimate_tokens(doc_msg), chatbot.MAX_TEXT_DOC_TOKENS + 200)


class SubPipelineSlicesAndFallbackTests(unittest.TestCase):
    def test_agent_router_and_reformulate_query_use_last_6_messages(self):
        history = [
            {"role": "user", "content": f"msg-{i}"}
            for i in range(8)
        ]
        router_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="none"))])
        with patch.object(agent_router.client.chat.completions, "create", return_value=router_resp) as router_create:
            agent_router.detect_tools("tell me more", context=history)
        router_prompt = router_create.call_args.kwargs["messages"][1]["content"]
        self.assertNotIn("msg-1", router_prompt)
        self.assertIn("msg-2", router_prompt)
        self.assertIn("msg-7", router_prompt)

        ref_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="python 3.13"))])
        with patch.object(chatbot.client.chat.completions, "create", return_value=ref_resp) as ref_create:
            chatbot.reformulate_query("latest version", "search", history)
        ref_prompt = ref_create.call_args.kwargs["messages"][1]["content"]
        self.assertNotIn("msg-1", ref_prompt)
        self.assertIn("msg-2", ref_prompt)
        self.assertIn("msg-7", ref_prompt)

    def test_fallback_trims_history_on_context_length_error(self):
        history = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"H{i}"}
            for i in range(10)
        ]
        conv = {"_id": "conv-fb", "title": "Fallback", "messages": history}

        class ContextError(Exception):
            status_code = 400

        fallback_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Recovered."))]
        )

        with (
            patch.object(chatbot, "get_conversation", side_effect=[conv, conv]),
            patch.object(chatbot, "save_message"),
            patch.object(chatbot, "get_user_settings", return_value={"ai": {}, "memory": {"memory_enabled": False}}),
            patch.object(chatbot, "detect_tools", return_value=[]),
            patch.object(
                chatbot.client.chat.completions,
                "create",
                side_effect=[ContextError("maximum context length exceeded"), fallback_resp],
            ) as create,
        ):
            res = chatbot.chat("alice", "conv-fb", "H9")

        self.assertEqual(res["response"], "Recovered.")
        self.assertEqual(create.call_count, 2)
        first_msgs = create.call_args_list[0].kwargs["messages"]
        second_msgs = create.call_args_list[1].kwargs["messages"]
        self.assertEqual(create.call_args_list[1].kwargs["model"], "openai/gpt-oss-20b")
        self.assertLess(len(second_msgs), len(first_msgs))
        self.assertEqual(second_msgs[0]["role"], "system")
        self.assertEqual(second_msgs[-1]["content"], "H9")


if __name__ == "__main__":
    unittest.main()
