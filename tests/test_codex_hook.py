"""Unit tests for codex_motivation_reanchor.py lifecycle hook."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "codex_motivation_reanchor.py"


class CodexMotivationReanchorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="codex-mot-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = self.root / "repo"
        self.ws.mkdir()
        self.tmpdir = self.root / "tmp"
        self.tmpdir.mkdir()
        self.env = {**os.environ, "TMPDIR": str(self.tmpdir)}
        self.sid = "codex-session-001"

    def run_hook(self, payload: dict, *, raw_stdin: str | None = None, extra_env: dict | None = None) -> dict:
        stdin_text = raw_stdin if raw_stdin is not None else json.dumps(payload, ensure_ascii=False)
        env = {**self.env, **(extra_env or {})}
        proc = subprocess.run(
            [sys.executable, str(HOOK)],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def ctx(self, result: dict) -> str:
        return result.get("hookSpecificOutput", {}).get("additionalContext", "")

    def write_ledger(self, entries: list[dict], workline: str = "DemoApp"):
        state = self.ws / ".agent-state"
        state.mkdir(exist_ok=True)
        (state / "ledger.json").write_text(
            json.dumps({
                "schema_version": 1,
                "workline": workline,
                "updated_at": "2026-12-16T00:00:00+00:00",
                "next_seq": {"M": 5, "C": 2, "X": 1, "D": 1, "Q": 1},
                "entries": entries,
                "progress": {"baseline": "", "next_step": ""},
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    def test_silent_when_no_anchors(self):
        out = self.run_hook({"hook_event_name": "SessionStart", "session_id": self.sid, "cwd": str(self.ws), "source": "startup"})
        self.assertEqual(out, {})
        out2 = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "帮我改下bug"})
        self.assertEqual(out2, {})

    def test_session_start_precompact_latch_and_reanchor(self):
        self.write_ledger([
            {"id": "M2", "kind": "motivation", "scope": "space:v1", "status": "active", "text": "任务核心反差"},
            {"id": "M1", "kind": "motivation", "scope": "global", "status": "active", "text": "项目灵魂主定位"},
            {"id": "C1", "kind": "constraint", "scope": "global", "status": "active", "text": "纯工程约束不混入"},
        ])
        # Startup injects once with M1 before M2
        r1 = self.run_hook({"hook_event_name": "SessionStart", "session_id": self.sid, "cwd": str(self.ws), "source": "startup"})
        self.assertEqual(r1["hookSpecificOutput"]["hookEventName"], "SessionStart")
        m1 = self.ctx(r1)
        self.assertIn("会话启动", m1)
        self.assertLess(m1.index("M1"), m1.index("M2"))
        self.assertNotIn("纯工程约束不混入", m1)

        # Normal prompt immediately after stays silent
        r2 = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "实现第一步"})
        self.assertEqual(r2, {})

        # PreCompact sets latch and returns {} (never emits additionalContext)
        rc = self.run_hook({"hook_event_name": "PreCompact", "session_id": self.sid, "cwd": str(self.ws)})
        self.assertEqual(rc, {})

        # Next UserPromptSubmit consumes compaction latch immediately
        r3 = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "继续"})
        self.assertEqual(r3["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("压缩后自动回锚", self.ctx(r3))
        self.assertIn("M1", self.ctx(r3))

        # Following prompt stays silent (latch consumed)
        r4 = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "继续下一步"})
        self.assertEqual(r4, {})

        # SessionStart with source=compact also fires compaction banner directly
        r5 = self.run_hook({"hook_event_name": "SessionStart", "session_id": self.sid, "cwd": str(self.ws), "source": "compact"})
        self.assertIn("压缩后自动回锚", self.ctx(r5))

    def test_critique_guard_horizon_and_session_anchor_env(self):
        anchor_file = self.root / "my_session_anchor.md"
        anchor_file.write_text("真问题: 保持视觉反差\n禁止削足适履: 不可删除核心钩子", encoding="utf-8")
        extra = {"CODEX_MOTIVATION_ANCHOR": str(anchor_file)}

        # Turn 1 cold start via UserPromptSubmit (even if SessionStart never ran)
        r1 = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "开始做方案"}, extra_env=extra)
        self.assertIn("会话启动", self.ctx(r1))
        self.assertIn("保持视觉反差", self.ctx(r1))

        # Turn 2 critique within cooldown (2 - 1 = 1 < 2) -> silent
        self.assertEqual(
            self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "这个笑太假了"}, extra_env=extra),
            {},
        )

        # Turn 3 critique after cooldown (3 - 1 = 2 >= 2) -> critique_guard fires
        r3 = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "这个笑太假了"}, extra_env=extra)
        self.assertIn("返修防削足适履", self.ctx(r3))

        # Duplicate critique ignored
        for i in range(4, 14):
            res = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": f"推进第{i}步"}, extra_env=extra)
            self.assertEqual(res, {})

        # Turn 14 casual ack stays silent even past horizon (14 - 3 = 11 < 12), Turn 15 hits horizon (15 - 3 = 12)
        self.assertEqual(
            self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "好的"}, extra_env=extra),
            {},
        )
        r_hor = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": self.sid, "cwd": str(self.ws), "prompt": "继续检查结果"}, extra_env=extra)
        self.assertIn("长程防漂移复述", self.ctx(r_hor))

    def test_fail_open_on_malformed_input(self):
        self.assertEqual(self.run_hook({}, raw_stdin="{invalid"), {})


if __name__ == "__main__":
    unittest.main()
