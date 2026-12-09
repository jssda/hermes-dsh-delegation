"""Transcript tools: zstd/plain reading, turn aggregation, filters and budgets."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_DIR))

import transcript  # noqa: E402

ZSTD = shutil.which("zstd")


def _event(kind: str, seq: int, time: int, data: dict) -> dict:
    return {"type": kind, "seq": seq, "time": time, "data": data}


def _base_events(session_id: str, cwd: str) -> list[dict]:
    """Two turns: tools and errors in T1, a spliced message and exit code in T2."""
    return [
        _event("session/title", 1, 1_700_000_001_000, {"title": "登录修复会话"}),
        _event(
            "request/context",
            2,
            1_700_000_002_000,
            {"provider": "acme", "model": "demo-1", "contextWindow": 128000},
        ),
        _event("turn/start", 3, 1_700_000_010_000, {"turn": 1}),
        _event("step/start", 4, 1_700_000_011_000, {"turn": 1, "step": 1}),
        _event(
            "user/message",
            5,
            1_700_000_012_000,
            {
                "content": [{"type": "text", "text": "修复登录\n先看日志"}],
                "source": {"kind": "user"},
                "role": "user",
                "id": "user-1",
            },
        ),
        _event(
            "user/message",
            6,
            1_700_000_013_000,
            {
                "content": [{"type": "text", "text": "注入的时间上下文"}],
                "source": {"kind": "time-context"},
                "role": "user",
                "id": "noise-1",
            },
        ),
        _event(
            "user/message",
            7,
            1_700_000_014_000,
            {
                "content": [{"type": "text", "text": "注入的代理说明"}],
                "source": {"kind": "agent-instructions"},
                "role": "user",
                "id": "noise-2",
            },
        ),
        _event(
            "user/message",
            8,
            1_700_000_015_000,
            {
                "content": [{"type": "text", "text": "注入的技能目录"}],
                "source": {"kind": "skill-catalog"},
                "role": "user",
                "id": "noise-3",
            },
        ),
        _event(
            "user/message",
            9,
            1_700_000_016_000,
            {
                "content": [{"type": "text", "text": "注入的运行时上下文"}],
                "source": {"kind": "runtime-context"},
                "role": "user",
                "id": "noise-4",
            },
        ),
        _event(
            "developer/message",
            10,
            1_700_000_017_000,
            {"content": [{"type": "text", "text": "开发者注入"}]},
        ),
        _event(
            "assistant/message",
            11,
            1_700_000_018_000,
            {
                "turn": 1,
                "step": 1,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "reasoning", "text": "思考：先看日志"},
                        {"type": "text", "text": "我来修复登录。"},
                        {
                            "type": "tool-call",
                            "id": "call-ok",
                            "name": "bash",
                            "arguments": '{"command":"pytest -q"}',
                        },
                    ],
                    "source": {"provider": "acme", "model": "demo-1"},
                },
                "usage": {
                    "inputTokens": 100,
                    "outputTokens": 20,
                    "totalTokens": 120,
                    "cacheReadTokens": 5,
                },
                "stream": [{"type": "chunk", "text": "SHOULD_NOT_APPEAR"}],
            },
        ),
        _event(
            "tool/call",
            12,
            1_700_000_019_000,
            {"turn": 1, "step": 1, "callId": "call-ok", "name": "bash", "arguments": '{"command":"pytest -q"}'},
        ),
        _event(
            "tool/result",
            13,
            1_700_000_020_000,
            {
                "turn": 1,
                "step": 1,
                "message": {
                    "role": "tool",
                    "toolCallId": "call-ok",
                    "isError": False,
                    "content": [{"type": "text", "text": "1 passed"}],
                },
            },
        ),
        _event(
            "tool/call",
            14,
            1_700_000_021_000,
            {
                "turn": 1,
                "step": 1,
                "callId": "call-bad",
                "name": "edit",
                "arguments": '{"file_path":"/tmp/a.py","old_string":"x","new_string":"y"}',
            },
        ),
        _event(
            "tool/result",
            15,
            1_700_000_022_000,
            {
                "turn": 1,
                "step": 1,
                "message": {
                    "role": "tool",
                    "toolCallId": "call-bad",
                    "isError": True,
                    "content": [{"type": "text", "text": "Error: old_string was not found"}],
                },
            },
        ),
        _event("step/end", 16, 1_700_000_023_000, {"turn": 1, "step": 1}),
        _event("step/start", 17, 1_700_000_024_000, {"turn": 1, "step": 2}),
        _event(
            "assistant/message",
            18,
            1_700_000_025_000,
            {
                "turn": 1,
                "step": 2,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "reasoning", "text": "确认测试通过"},
                        {"type": "text", "text": "修好了，测试通过。"},
                    ],
                    "source": {"provider": "acme", "model": "demo-1"},
                },
                "usage": {
                    "inputTokens": 200,
                    "outputTokens": 30,
                    "totalTokens": 230,
                    "cacheReadTokens": 10,
                },
            },
        ),
        _event("step/end", 19, 1_700_000_026_000, {"turn": 1, "step": 2}),
        _event(
            "compaction/summary",
            20,
            1_700_000_027_000,
            {"summary": [{"type": "text", "text": "早期上下文摘要"}]},
        ),
        _event(
            "deliverables/presented",
            21,
            1_700_000_028_000,
            {"turn": 1, "files": [{"description": "改动说明", "path": "/tmp/docs/DELIVERY.md"}]},
        ),
        _event("turn/end", 22, 1_700_000_029_000, {"turn": 1, "reason": {"kind": "completed"}}),
        _event("turn/start", 23, 1_700_000_030_000, {"turn": 2}),
        _event("step/start", 24, 1_700_000_031_000, {"turn": 2, "step": 1}),
        _event(
            "agent/inbox/spliced",
            25,
            1_700_000_032_000,
            {
                "inserted": [
                    {
                        "content": [{"type": "text", "text": "补充：用 uv 跑"}],
                        "source": {"kind": "user"},
                        "role": "user",
                        "id": "user-2",
                    }
                ]
            },
        ),
        _event(
            "user/message",
            26,
            1_700_000_033_000,
            {
                "content": [{"type": "text", "text": "补充：用 uv 跑"}],
                "source": {"kind": "user"},
                "role": "user",
                "id": "user-2",
            },
        ),
        _event(
            "assistant/message",
            27,
            1_700_000_034_000,
            {
                "turn": 2,
                "step": 1,
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "reasoning", "text": "第二轮推理"},
                        {"type": "text", "text": "第二轮回答"},
                    ],
                    "source": {"provider": "acme", "model": "demo-1"},
                },
                "usage": {
                    "inputTokens": 300,
                    "outputTokens": 40,
                    "totalTokens": 340,
                    "cacheReadTokens": 0,
                },
            },
        ),
        _event(
            "tool/call",
            28,
            1_700_000_035_000,
            {"turn": 2, "step": 1, "callId": "call-exit", "name": "bash", "arguments": '{"command":"false"}'},
        ),
        _event(
            "tool/result",
            29,
            1_700_000_036_000,
            {
                "turn": 2,
                "step": 1,
                "message": {
                    "role": "tool",
                    "toolCallId": "call-exit",
                    "isError": False,
                    "content": [{"type": "text", "text": "[exit code: 1]"}],
                },
            },
        ),
        _event("step/end", 30, 1_700_000_037_000, {"turn": 2, "step": 1}),
        _event("turn/end", 31, 1_700_000_038_000, {"turn": 2, "reason": {"kind": "interrupted"}}),
    ]


class TranscriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "dsh"
        self.sessions = self.root / "sessions"
        self.sessions.mkdir(parents=True)
        patcher = mock.patch.dict(
            os.environ,
            {
                "DSH_HOME": str(self.root),
                "HERMES_DSH_DELEGATION_STATE_DIR": str(self.root / "state"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(
        self,
        session_id: str,
        events: list[dict] | None = None,
        *,
        title: str = "登录修复会话",
        cwd: str = "/tmp/project",
        zstd: bool = True,
        filename: str | None = None,
        mtime: float | None = None,
        directory: str | None = None,
    ) -> Path:
        folder = self.sessions / "--tmp-project--" / (directory or session_id)
        folder.mkdir(parents=True, exist_ok=True)
        header = {
            "type": "session",
            "version": 4,
            "id": session_id,
            "createdAt": 1_700_000_000_000,
            "cwd": cwd,
        }
        records = [header, *(events if events is not None else _base_events(session_id, cwd))]
        if events is None and title != "登录修复会话":
            records[1]["data"]["title"] = title
        payload = ("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n").encode()
        name = filename or ("session.v4.jsonl.zstd" if zstd else "session.v4.jsonl")
        path = folder / name
        if zstd:
            if not ZSTD:
                self.skipTest("zstd CLI not available")
            with path.open("wb") as handle:
                subprocess.run([ZSTD, "-q", "-c"], input=payload, stdout=handle, check=True)
        else:
            path.write_bytes(payload)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def _read(self, **args: object) -> dict:
        return json.loads(transcript.handle_dsh_read({"session_id": self.sid, **args}))

    def _detail(self, **args: object) -> dict:
        return json.loads(transcript.handle_dsh_detail({"session_id": self.sid, **args}))

    def setUpSession(self) -> None:
        self.sid = "session-12345678-1111-1111-1111-111111111111"
        self.path = self._write(self.sid)

    # -- meta and aggregation ----------------------------------------------

    def test_header_title_and_request_context(self) -> None:
        self.setUpSession()
        meta = transcript.read_meta(self.path)
        self.assertEqual(meta["id"], self.sid)
        self.assertEqual(meta["title"], "登录修复会话")
        self.assertEqual(meta["cwd"], "/tmp/project")
        self.assertEqual(meta["created_at"], 1_700_000_000_000)

        session = transcript.load_session(self.path)
        self.assertEqual(session.provider, "acme")
        self.assertEqual(session.model, "demo-1")
        self.assertEqual(session.context_window, 128000)

    def test_turns_steps_tools_and_reasons(self) -> None:
        self.setUpSession()
        session = transcript.load_session(self.path)
        self.assertEqual(len(session.turns), 2)
        self.assertEqual(session.total_steps, 3)
        self.assertEqual(session.total_tool_calls, 3)
        self.assertEqual(session.turns[0].reason, "completed")
        self.assertEqual(session.turns[1].reason, "interrupted")
        self.assertEqual(len(session.turns[0].tool_calls), 2)
        self.assertEqual(len(session.turns[1].tool_calls), 1)

    def test_user_messages_dedupe_spliced_and_message(self) -> None:
        self.setUpSession()
        session = transcript.load_session(self.path)
        turn = session.turns[1]
        real = [item for item in turn.user_messages if item.source_kind == "user"]
        self.assertEqual([item.text for item in real], ["补充：用 uv 跑"])
        self.assertIn("补充：用 uv 跑", json.loads(
            transcript.handle_dsh_read({"session_id": self.sid})
        )["text"])

    # -- read ---------------------------------------------------------------

    def test_read_filters_injected_noise_by_default(self) -> None:
        self.setUpSession()
        text = self._read()["text"]
        self.assertIn("修复登录", text)
        for needle in ("注入的时间上下文", "注入的代理说明", "注入的技能目录", "注入的运行时上下文", "开发者注入"):
            self.assertNotIn(needle, text)

        injected = self._read(injected=True)["text"]
        self.assertIn("注入的时间上下文", injected)
        self.assertIn("注入的技能目录", injected)

    def test_read_marks_errors_exit_codes_and_deliverables(self) -> None:
        self.setUpSession()
        text = self._read()["text"]
        self.assertIn("▸ edit", text)
        self.assertIn("→ 失败", text)
        self.assertIn("→ exit 1", text)
        self.assertIn("[压缩] 早期上下文摘要", text)
        self.assertIn("[交付物] /tmp/docs/DELIVERY.md", text)

    def test_read_omits_reasoning_unless_asked(self) -> None:
        self.setUpSession()
        text = self._read()["text"]
        self.assertNotIn("思考：先看日志", text)
        self.assertNotIn("SHOULD_NOT_APPEAR", text)
        with_reasoning = self._read(reasoning=True)["text"]
        self.assertIn("确认测试通过", with_reasoning)

    def test_read_can_select_turns(self) -> None:
        self.setUpSession()
        text = self._read(turns="2")["text"]
        self.assertIn("T2 ", text)
        self.assertNotIn("T1 ", text)
        self.assertNotIn("修好了，测试通过。", text)

    def test_read_without_tools_hides_tool_lines(self) -> None:
        self.setUpSession()
        text = self._read(tools=False)["text"]
        self.assertNotIn("▸ ", text)
        self.assertIn("tools=2", text)

    # -- detail -------------------------------------------------------------

    def test_detail_expands_reasoning_arguments_and_results(self) -> None:
        self.setUpSession()
        text = self._detail(turn=1)["text"]
        self.assertIn("思考：先看日志", text)
        self.assertIn("确认测试通过", text)
        self.assertIn('"command": "pytest -q"', text)
        self.assertIn("Error: old_string was not found", text)
        self.assertIn("[失败]", text)
        self.assertIn("[usage] in=100 out=20 total=120 cache=5", text)
        self.assertIn("结束: completed", text)
        for needle in ("注入的时间上下文", "注入的代理说明", "注入的技能目录", "注入的运行时上下文"):
            self.assertNotIn(needle, text)

    def test_detail_filters_by_step(self) -> None:
        self.setUpSession()
        text = self._detail(turn=1, step=2)["text"]
        self.assertIn("确认测试通过", text)
        self.assertNotIn("思考：先看日志", text)
        self.assertNotIn("pytest -q", text)

    def test_detail_result_truncation_and_full(self) -> None:
        sid = "session-aaaaaaaa-1111-1111-1111-111111111111"
        long_text = "Z" * 5000
        events = [
            _event("turn/start", 1, 1_700_000_010_000, {"turn": 1}),
            _event("step/start", 2, 1_700_000_011_000, {"turn": 1, "step": 1}),
            _event("tool/call", 3, 1_700_000_012_000, {
                "turn": 1, "step": 1, "callId": "call-1", "name": "read", "arguments": "{}",
            }),
            _event("tool/result", 4, 1_700_000_013_000, {
                "turn": 1,
                "step": 1,
                "message": {
                    "role": "tool",
                    "toolCallId": "call-1",
                    "isError": False,
                    "content": [{"type": "text", "text": long_text}],
                },
            }),
            _event("turn/end", 5, 1_700_000_014_000, {"turn": 1, "reason": {"kind": "completed"}}),
        ]
        self._write(sid, events)
        clipped = json.loads(
            transcript.handle_dsh_detail(
                {"session_id": sid, "turn": 1, "max_result_chars": 10, "max_chars": 40000}
            )
        )["text"]
        self.assertIn("…[截断，共 5000 字符]", clipped)
        whole = json.loads(
            transcript.handle_dsh_detail(
                {"session_id": sid, "turn": 1, "max_result_chars": 10, "full": True}
            )
        )["text"]
        self.assertIn(long_text, whole)

    def test_detail_unknown_turn_is_clear(self) -> None:
        self.setUpSession()
        result = self._detail(turn=99)
        self.assertFalse(result["ok"])
        self.assertIn("没有第 99 轮", result["error"])

    # -- edge cases ---------------------------------------------------------

    def test_plain_jsonl_is_supported(self) -> None:
        sid = "session-bbbbbbbb-2222-2222-2222-222222222222"
        self._write(sid, zstd=False)
        session = transcript.load_session(self.sessions / "--tmp-project--" / sid / "session.v4.jsonl")
        self.assertEqual(len(session.turns), 2)

    def test_half_written_line_is_dropped(self) -> None:
        sid = "session-cccccccc-3333-3333-3333-333333333333"
        folder = self.sessions / "--tmp-project--" / sid
        folder.mkdir(parents=True)
        header = {"type": "session", "version": 4, "id": sid, "createdAt": 1, "cwd": "/tmp"}
        records = [
            header,
            _event("turn/start", 1, 2, {"turn": 1}),
            _event("step/start", 2, 3, {"turn": 1, "step": 1}),
        ]
        body = "\n".join(json.dumps(item) for item in records)
        body += '\n{"type": "turn/end", "seq": 3, "time": 4, "data": {"turn": 1'
        path = folder / "session.v4.jsonl"
        path.write_text(body, encoding="utf-8")

        session = transcript.load_session(path)
        self.assertEqual(len(session.turns), 1)
        self.assertEqual(session.turns[0].end_time, 0)

    def test_truncated_zstd_is_tolerated(self) -> None:
        if not ZSTD:
            self.skipTest("zstd CLI not available")
        sid = "session-dddddddd-4444-4444-4444-444444444444"
        folder = self.sessions / "--tmp-project--" / sid
        folder.mkdir(parents=True)
        header = {"type": "session", "version": 4, "id": sid, "createdAt": 1, "cwd": "/tmp"}
        records = [header, *_base_events(sid, "/tmp")]
        payload = ("\n".join(json.dumps(item) for item in records) + "\n").encode()
        complete = subprocess.run([ZSTD, "-q", "-c"], input=payload, capture_output=True, check=True).stdout
        path = folder / "session.v4.jsonl.zstd"
        path.write_bytes(complete[:-2])  # cut the frame trailer, keep the complete lines

        session = transcript.load_session(path)
        self.assertGreaterEqual(len(session.turns), 1)
        self.assertEqual(session.id, sid)

    def test_header_only_session(self) -> None:
        sid = "session-eeeeeeee-5555-5555-5555-555555555555"
        self._write(sid, [])
        self.sid = sid
        text = self._read()["text"]
        self.assertIn("轮数: 0", text)
        self.assertIn("（没有轮次）", text)
        self.assertFalse(self._detail(turn=1)["ok"])

    def test_turn_without_tools(self) -> None:
        sid = "session-ffffffff-6666-6666-6666-666666666666"
        events = [
            _event("turn/start", 1, 1_700_000_010_000, {"turn": 1}),
            _event("step/start", 2, 1_700_000_011_000, {"turn": 1, "step": 1}),
            _event("assistant/message", 3, 1_700_000_012_000, {
                "turn": 1,
                "step": 1,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "不需要工具"}],
                },
                "usage": {"inputTokens": 1, "outputTokens": 1},
            }),
            _event("step/end", 4, 1_700_000_013_000, {"turn": 1, "step": 1}),
            _event("turn/end", 5, 1_700_000_014_000, {"turn": 1, "reason": {"kind": "completed"}}),
        ]
        self._write(sid, events)
        self.sid = sid
        text = self._read()["text"]
        self.assertIn("T1 ", text)
        self.assertIn("tools=0", text)
        self.assertNotIn("▸ ", text)

    # -- id resolution and path safety -------------------------------------

    def test_exact_bare_and_prefix_resolution(self) -> None:
        self.setUpSession()
        exact = transcript.resolve_session(self.sid)
        self.assertIsNotNone(exact.path)
        self.assertEqual(exact.session_id, self.sid)

        bare = transcript.resolve_session(self.sid.removeprefix("session-"))
        self.assertIsNotNone(bare.path)
        self.assertEqual(bare.session_id, self.sid)

        prefix = transcript.resolve_session("session-12345678")
        self.assertIsNotNone(prefix.path)
        self.assertEqual(prefix.session_id, self.sid)

    def test_ambiguous_id_returns_candidates(self) -> None:
        first = "session-12345678-1111-1111-1111-111111111111"
        second = "session-12345678-2222-2222-2222-222222222222"
        self._write(first)
        self._write(second)
        result = transcript.resolve_session("session-12345678")
        self.assertIsNone(result.path)
        self.assertEqual(len(result.candidates), 2)
        self.assertEqual({item["id"] for item in result.candidates}, {first, second})
        for item in result.candidates:
            self.assertIn("title", item)
            self.assertIn("cwd", item)
            self.assertIn("mtime", item)
        self.assertIn("补足更多字符", result.error)

    def test_unknown_id_points_at_dsh_sessions(self) -> None:
        self.setUpSession()
        result = transcript.resolve_session("session-99999999")
        self.assertIsNone(result.path)
        self.assertIn("dsh_sessions", result.error)

    def test_path_escape_is_rejected(self) -> None:
        outside = Path(self.tmp.name) / "outside" / "session-x"
        outside.mkdir(parents=True)
        (outside / "session.v4.jsonl").write_text(
            json.dumps({"type": "session", "id": "session-x", "version": 4, "cwd": "/tmp"}) + "\n",
            encoding="utf-8",
        )
        for value in (str(outside), "../outside/session-x", "..", "/tmp/session-x"):
            result = transcript.resolve_session(value)
            self.assertIsNone(result.path)
            self.assertTrue(result.error)

    def test_absolute_path_through_handler_is_rejected(self) -> None:
        self.setUpSession()
        result = json.loads(
            transcript.handle_dsh_read({"session_id": str(self.sessions / "x")})
        )
        self.assertFalse(result["ok"])
        self.assertIn("绝对路径", result["error"])

    # -- list ---------------------------------------------------------------

    def test_sessions_listing_query_limit_and_shape(self) -> None:
        old = "session-11111111-1111-1111-1111-111111111111"
        new = "session-22222222-2222-2222-2222-222222222222"
        self._write(old, title="旧会话", cwd="/tmp/old", mtime=1_600_000_000)
        self._write(new, title="新会话", cwd="/tmp/new", mtime=1_700_000_000)
        # exact events created above use the default title; rewrite it in place
        for sid, title, cwd in ((old, "旧会话", "/tmp/old"), (new, "新会话", "/tmp/new")):
            path = self.sessions / "--tmp-project--" / sid / "session.v4.jsonl.zstd"
            meta = transcript.read_meta(path)
            self.assertEqual(meta["title"], title)

        data = json.loads(transcript.handle_dsh_sessions({"limit": 10}))
        self.assertTrue(data["ok"])
        self.assertEqual([row["id"] for row in data["sessions"]], ["22222222", "11111111"])
        row = data["sessions"][0]
        self.assertEqual(set(row), {"id", "title", "cwd", "mtime", "bytes"})
        self.assertEqual(row["cwd"], "/tmp/new")

        matched = json.loads(transcript.handle_dsh_sessions({"query": "OLD"}))
        self.assertEqual([row["cwd"] for row in matched["sessions"]], ["/tmp/old"])
        limited = json.loads(transcript.handle_dsh_sessions({"limit": 1}))
        self.assertEqual(limited["returned"], 1)
        self.assertTrue(limited["truncated"])

    def test_listing_stops_after_header_and_title(self) -> None:
        self.setUpSession()
        seen = {"count": 0}
        original = transcript.iter_lines

        def counting(path: Path):
            for line in original(path):
                seen["count"] += 1
                yield line

        with mock.patch.object(transcript, "iter_lines", counting):
            transcript.read_meta(self.path)
        self.assertLessEqual(seen["count"], 5)

    # -- budgets ------------------------------------------------------------

    def test_read_budget_stops_with_hint(self) -> None:
        sid = "session-77777777-7777-7777-7777-777777777777"
        events = []
        seq = 1
        time = 1_700_000_000_000
        for turn in range(1, 7):
            events.append(_event("turn/start", seq, time, {"turn": turn}))
            seq += 1
            events.append(_event("step/start", seq, time + 1, {"turn": turn, "step": 1}))
            seq += 1
            events.append(_event("assistant/message", seq, time + 2, {
                "turn": turn,
                "step": 1,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "回答" + ("很长" * 300)}],
                },
                "usage": {"inputTokens": turn, "outputTokens": turn, "totalTokens": 2 * turn},
            }))
            seq += 1
            events.append(_event("step/end", seq, time + 3, {"turn": turn, "step": 1}))
            seq += 1
            events.append(_event("turn/end", seq, time + 4, {"turn": turn, "reason": {"kind": "completed"}}))
            seq += 1
            time += 10
        self._write(sid, events)
        self.sid = sid

        raw = transcript.handle_dsh_read({"session_id": sid, "max_chars": 1200})
        self.assertLessEqual(len(raw), 1200)
        text = json.loads(raw)["text"]
        self.assertIn("[已输出到 T", text)
        self.assertIn('turns="', text)
        self.assertIn("还剩", text)

    def test_detail_budget_truncates_unless_full(self) -> None:
        self.setUpSession()
        clipped = json.loads(
            transcript.handle_dsh_detail({"session_id": self.sid, "turn": 1, "max_chars": 400})
        )["text"]
        self.assertIn("已截断", clipped)
        whole = json.loads(
            transcript.handle_dsh_detail(
                {"session_id": self.sid, "turn": 1, "max_chars": 400, "full": True}
            )
        )["text"]
        self.assertNotIn("已截断", whole)

    # -- registration -------------------------------------------------------

    def test_register_registers_three_tools_and_hooks_ignore_them(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "hermes_dsh_delegation_transcript_test",
            PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        plugin = importlib.util.module_from_spec(spec)
        sys.modules["hermes_dsh_delegation_transcript_test"] = plugin
        spec.loader.exec_module(plugin)

        class FakeCtx:
            def __init__(self) -> None:
                self.tools: list[dict] = []
                self.hooks: list[str] = []
                self.prompts: list[dict] = []

            def register_tool(self, **kwargs: object) -> None:
                self.tools.append(kwargs)

            def register_hook(self, name: str, handler: object) -> None:
                self.hooks.append(name)

            def register_system_prompt_section(self, **kwargs: object) -> None:
                self.prompts.append(kwargs)

        ctx = FakeCtx()
        plugin.register(ctx)
        self.assertEqual(
            [tool["name"] for tool in ctx.tools],
            ["dsh_sessions", "dsh_read", "dsh_detail"],
        )
        self.assertEqual(
            ctx.hooks,
            ["pre_tool_call", "transform_tool_result", "post_tool_call"],
        )
        self.assertTrue(all(tool["toolset"] == "dsh" for tool in ctx.tools))
        self.assertTrue(all(callable(tool["handler"]) for tool in ctx.tools))

        state = Path(os.environ["HERMES_DSH_DELEGATION_STATE_DIR"])
        before = set(state.glob("*.json")) if state.exists() else set()
        for tool in ("dsh_sessions", "dsh_read", "dsh_detail"):
            self.assertIsNone(plugin.pre_tool_call(tool, {"session_id": "x"}))
            self.assertIsNone(plugin.transform_tool_result(tool, {"session_id": "x"}, "{}"))
            self.assertIsNone(plugin.post_tool_call(tool, {"session_id": "x"}, "{}", status="ok"))
        after = set(state.glob("*.json")) if state.exists() else set()
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
