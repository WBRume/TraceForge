import asyncio
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BACKEND_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from app.agents import AgentEvent  # noqa: E402
from app.engine.session import TaskAgentEngine  # noqa: E402


class WorkflowExecutionLogPolicyTest(unittest.IsolatedAsyncioTestCase):
    def _engine(self) -> TaskAgentEngine:
        with patch.object(TaskAgentEngine, "_create_engine_backend", return_value=MagicMock()):
            engine = TaskAgentEngine("task-1", "ws-1", "user-1")
        engine.logs.queue = MagicMock()
        engine.segments.record = MagicMock()
        engine.frontend.push = AsyncMock()
        engine.frontend.push_chat = AsyncMock()
        return engine

    async def test_text_and_provider_debug_events_are_not_execution_logs(self):
        engine = self._engine()

        await engine.handle_agent_event(
            AgentEvent(
                type="text",
                payload={"text": "assistant reply"},
                provider="opencode",
            )
        )
        await engine.handle_agent_event(
            AgentEvent(
                type="log",
                payload={"level": "debug", "message": "provider status"},
                provider="opencode",
            )
        )

        engine.frontend.push_chat.assert_awaited_once_with("assistant", "assistant reply")
        engine.logs.queue.assert_not_called()

    async def test_thinking_delta_throttles_and_snapshot_replaces(self):
        engine = self._engine()

        # delta 帧：累积 buffer、节流发送（不立即推 WS）
        await engine.handle_agent_event(
            AgentEvent(
                type="thinking",
                payload={"text": "check", "delta": "check"},
                provider="dsh",
            )
        )
        await engine.handle_agent_event(
            AgentEvent(
                type="thinking",
                payload={"text": "ing", "delta": "ing"},
                provider="dsh",
            )
        )
        self.assertEqual(engine.thinking.content, "checking")
        self.assertEqual(engine.frontend.push.await_count, 0)

        # 快照帧（无 delta 键）：整体替换 + 立即发送
        await engine.handle_agent_event(
            AgentEvent(
                type="thinking",
                payload={"text": "FINAL"},
                provider="dsh",
            )
        )
        self.assertEqual(engine.thinking.content, "FINAL")
        self.assertEqual(engine.frontend.push.await_count, 1)
        frame = engine.frontend.push.await_args.args[1]
        self.assertEqual(frame.get("content"), "FINAL")
        self.assertIsNone(frame.get("delta"))
        self.assertGreaterEqual(frame.get("sequence"), 1)
        self.assertFalse(frame.get("final"))

    async def test_thinking_delta_frame_merged_and_final(self):
        engine = self._engine()

        await engine.handle_agent_event(
            AgentEvent(
                type="thinking",
                payload={"text": "a", "delta": "a"},
                provider="dsh",
            )
        )
        await engine.handle_agent_event(
            AgentEvent(
                type="thinking",
                payload={"text": "b", "delta": "b"},
                provider="dsh",
            )
        )
        self.assertEqual(engine.frontend.push.await_count, 0)

        # 节流窗口到期：两条 delta 合并为一帧增量
        await asyncio.sleep(0.3)
        self.assertEqual(engine.frontend.push.await_count, 1)
        frame = engine.frontend.push.await_args.args[1]
        self.assertEqual(frame.get("delta"), "ab")
        self.assertEqual(frame.get("content"), "")
        self.assertEqual(frame.get("sequence"), 1)
        self.assertFalse(frame.get("final"))

        # 收口帧：快照语义 + final 标记
        await engine.thinking.finish()
        self.assertEqual(engine.frontend.push.await_count, 2)
        final_frame = engine.frontend.push.await_args.args[1]
        self.assertTrue(final_frame.get("final"))
        self.assertEqual(final_frame.get("content"), "ab")
        self.assertIsNone(final_frame.get("delta"))

    async def test_tool_events_are_persisted_once_each(self):
        engine = self._engine()
        engine.logs._enqueue = MagicMock()

        with (
            patch("app.engine.session.engine.skill_runtime_trace_service.enqueue_tool_use_trace"),
            patch("app.engine.session.engine.skill_runtime_trace_service.enqueue_tool_result_trace"),
        ):
            await engine.handle_agent_event(
                AgentEvent(
                    type="tool_use",
                    payload={
                        "tool_name": "read_file",
                        "tool_input": {"path": "README.md"},
                        "tool_use_id": "call-1",
                    },
                    provider="opencode",
                )
            )
            await engine.handle_agent_event(
                AgentEvent(
                    type="tool_result",
                    payload={
                        "tool_use_id": "call-1",
                        "output": "contents",
                        "is_error": False,
                    },
                    provider="opencode",
                )
            )

        engine.logs.queue.assert_not_called()
        assert engine.logs._enqueue.call_count == 2
        stored = [json.loads(call.args[0]) for call in engine.logs._enqueue.call_args_list]
        assert [record["event_type"] for record in stored] == ["tool_use", "tool_result"]
        assert all(record["payload"]["tool_use_id"] == "call-1" for record in stored)
        use, result = (record["payload"] for record in stored)
        assert use["tool_name"] == "read_file"
        assert use["tool_input"] == {"path": "README.md"}
        assert result["output"] == "contents"
        assert result["is_error"] is False

    async def test_compaction_event_keeps_observability_fallback(self):
        engine = self._engine()

        await engine.handle_agent_event(
            AgentEvent(
                type="context_compacted",
                payload={"summary": "tokens 120000 -> 32000"},
                provider="claude-code",
            )
        )

        engine.logs.queue.assert_called_once()
        assert engine.logs.queue.call_args.args[0].startswith("[compaction]")

    async def test_execution_logs_flush_as_one_batch(self):
        with patch.object(TaskAgentEngine, "_create_engine_backend", return_value=MagicMock()):
            engine = TaskAgentEngine("task-1", "ws-1", "user-1")
        engine.logs._persist_sync = MagicMock()

        with patch("app.engine.session.persistence.EXECUTION_LOG_FLUSH_INTERVAL_SECONDS", 0):
            engine.logs.queue("first")
            engine.logs.queue("second")
            await engine.logs.drain()

        engine.logs._persist_sync.assert_called_once()
        batch = engine.logs._persist_sync.call_args.args[0]
        assert [entry[0] for entry in batch] == ["first", "second"]
        assert batch[0][2] < batch[1][2]
