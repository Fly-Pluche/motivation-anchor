"""Unit tests for motivation_reanchor.py PreInvocation hook."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "antigravity_motivation_reanchor.py"


class MotivationReanchorHookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="motivation-hook-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = self.root / "repo"
        self.ws.mkdir()
        self.art = self.root / "brain" / "conv-test-001"
        self.art.mkdir(parents=True)
        self.transcript = self.art / ".system_generated" / "logs" / "transcript.jsonl"
        self.transcript.parent.mkdir(parents=True)

    def run_hook(self, payload: dict, raw_stdin: str | None = None) -> dict:
        stdin_text = raw_stdin if raw_stdin is not None else json.dumps(payload, ensure_ascii=False)
        proc = subprocess.run(
            [sys.executable, str(HOOK), "--event", "PreInvocation"],
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        # Strict protojson contract: ONLY injectSteps + terminationBehavior
        self.assertEqual(set(data.keys()), {"injectSteps", "terminationBehavior"})
        self.assertEqual(data["terminationBehavior"], "")
        for step in data["injectSteps"]:
            self.assertEqual(set(step.keys()), {"systemMessage"})
            self.assertEqual(set(step["systemMessage"].keys()), {"systemMessage"})
        return data

    def injected_text(self, result: dict) -> str:
        steps = result["injectSteps"]
        if not steps:
            return ""
        return steps[0]["systemMessage"]["systemMessage"]

    def make_payload(self, **overrides) -> dict:
        base = {
            "conversationId": "conv-test-001",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "transcriptPath": str(self.transcript),
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "initialNumSteps": 1,
            "lastUserInput": "帮我看看项目怎么推进",
        }
        base.update(overrides)
        return base

    def write_ledger_json(self, entries: list[dict], workline: str = "Agent Bubbles"):
        state_dir = self.ws / ".agent-state"
        state_dir.mkdir(exist_ok=True)
        (state_dir / "ledger.json").write_text(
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

    def write_session_anchor(self, text: str):
        scratch = self.art / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "motivation_anchor.md").write_text(text, encoding="utf-8")

    def append_transcript(self, record: dict):
        with self.transcript.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def test_idle_when_no_anchors_returns_empty_without_state(self):
        res = self.run_hook(self.make_payload())
        self.assertEqual(res["injectSteps"], [])
        self.assertFalse((self.art / "scratch" / ".motivation_reanchor_state.json").exists())

    def test_cold_start_and_debounce_with_global_and_task_motivations(self):
        self.write_ledger_json([
            {"id": "M2", "kind": "motivation", "scope": "space:promo", "status": "active",
             "text": "宣传片突出聊天气泡和同人萌宠"},
            {"id": "M1", "kind": "motivation", "scope": "global", "status": "active",
             "text": "主定位是AI对话气泡美化，sync只是副产品"},
            {"id": "M3", "kind": "motivation", "scope": "global", "status": "done",
             "text": "已关闭旧初心不应出现"},
            {"id": "C1", "kind": "constraint", "scope": "global", "status": "active",
             "text": "工程约束不应混入初心"},
        ])
        # Cold start fires once
        r1 = self.run_hook(self.make_payload(initialNumSteps=1, invocationNum=0))
        msg1 = self.injected_text(r1)
        self.assertIn("会话启动", msg1)
        self.assertLess(msg1.index("M1"), msg1.index("M2"))
        self.assertNotIn("已关闭旧初心", msg1)
        self.assertNotIn("工程约束不应混入初心", msg1)

        # Mid-turn follow-up and normal next turn stay silent
        self.assertEqual(self.injected_text(self.run_hook(self.make_payload(initialNumSteps=3, invocationNum=1))), "")
        self.assertEqual(self.injected_text(self.run_hook(self.make_payload(initialNumSteps=6, invocationNum=0, lastUserInput="继续优化一下文档"))), "")

    def test_compaction_reanchors_mid_turn_once_per_checkpoint(self):
        self.write_ledger_json([
            {"id": "M1", "kind": "motivation", "scope": "global", "status": "active",
             "text": "核心体验优先，修局部瑕疵禁删核心反差"},
        ])
        self.write_session_anchor("真问题: 保持视觉对比演示\n核心爽点: 前后反差钩子\n禁删项: 不可为过检删掉反差")
        # Historical checkpoint BEFORE cold start should not double-trigger
        self.append_transcript({"step_index": 10, "type": "CHECKPOINT", "content": "# Resuming from a compaction"})

        r1 = self.run_hook(self.make_payload(initialNumSteps=12, invocationNum=0))
        self.assertIn("会话启动", self.injected_text(r1))
        self.assertIn("前后反差钩子", self.injected_text(r1))

        # No new compaction -> silent mid-turn
        self.assertEqual(self.injected_text(self.run_hook(self.make_payload(initialNumSteps=15, invocationNum=2))), "")

        # New compaction occurs at step 25 -> fires immediately even at invocationNum=3
        self.append_transcript({"step_index": 25, "type": "CHECKPOINT", "content": "# Resuming from a compaction"})
        r2 = self.run_hook(self.make_payload(initialNumSteps=26, invocationNum=3))
        msg2 = self.injected_text(r2)
        self.assertIn("压缩后自动回锚", msg2)
        self.assertIn("M1", msg2)
        self.assertIn("前后反差钩子", msg2)

        # Next tool call after same compaction -> silent (strictly once per checkpoint)
        self.assertEqual(self.injected_text(self.run_hook(self.make_payload(initialNumSteps=28, invocationNum=4))), "")

        # Second compaction later -> fires once again
        self.append_transcript({"step_index": 90, "type": "CHECKPOINT", "content": "# Resuming from a compaction"})
        r3 = self.run_hook(self.make_payload(initialNumSteps=91, invocationNum=1))
        self.assertIn("压缩后自动回锚", self.injected_text(r3))

    def test_critique_guard_and_horizon_with_cooldown_and_casual_bypass(self):
        self.write_ledger_json([
            {"id": "M1", "kind": "motivation", "scope": "global", "status": "active",
             "text": "核心反差钩子不可牺牲"},
        ])
        # Cold start at step 1
        self.assertIn("会话启动", self.injected_text(self.run_hook(self.make_payload(initialNumSteps=1))))

        # Critique within cooldown (step 5 - 1 = 4 < 8) -> silent
        self.assertEqual(
            self.injected_text(self.run_hook(self.make_payload(initialNumSteps=5, lastUserInput="我感觉最后这个笑好假啊"))),
            "",
        )

        # Critique after cooldown (step 12 - 1 = 11 >= 8) -> fires critique_guard
        r_crit = self.run_hook(self.make_payload(initialNumSteps=12, lastUserInput="我感觉最后这个笑好假啊"))
        self.assertIn("返修防削足适履", self.injected_text(r_crit))

        # Duplicate critique text won't re-fire even after cooldown
        self.assertEqual(
            self.injected_text(self.run_hook(self.make_payload(initialNumSteps=25, lastUserInput="我感觉最后这个笑好假啊"))),
            "",
        )

        # Casual ack even after 60 steps stays silent
        self.assertEqual(
            self.injected_text(self.run_hook(self.make_payload(initialNumSteps=80, lastUserInput="好的"))),
            "",
        )

        # Substantive turn after >=55 steps fires horizon
        r_hor = self.run_hook(self.make_payload(initialNumSteps=82, lastUserInput="继续帮我出下一版尾帧"))
        self.assertIn("长程防漂移复述", self.injected_text(r_hor))

    def test_session_only_anchor_written_mid_turn_avoids_immediate_echo(self):
        # Turn 1: no anchor -> empty
        self.assertEqual(self.injected_text(self.run_hook(self.make_payload(initialNumSteps=1, invocationNum=0))), "")
        # Agent writes session anchor mid-turn (invocationNum=2)
        self.write_session_anchor("真问题: 验证核心假设\n不可牺牲: 真实端到端约束")
        self.assertEqual(self.injected_text(self.run_hook(self.make_payload(initialNumSteps=3, invocationNum=2))), "")
        # Next turn 2 steps later: should NOT awkwardly parrot what was just written
        self.assertEqual(self.injected_text(self.run_hook(self.make_payload(initialNumSteps=5, invocationNum=0, lastUserInput="下一步怎么做"))), "")
        # After compaction: DOES re-anchor immediately!
        self.append_transcript({"step_index": 20, "type": "CHECKPOINT", "content": "# Resuming from a compaction"})
        r_cp = self.run_hook(self.make_payload(initialNumSteps=21, invocationNum=1))
        self.assertIn("压缩后自动回锚", self.injected_text(r_cp))
        self.assertIn("真实端到端约束", self.injected_text(r_cp))

    def test_ledger_md_fallback_and_fail_open_on_bad_stdin(self):
        state_dir = self.ws / ".agent-state"
        state_dir.mkdir()
        (state_dir / "ledger.md").write_text(
            "# Demo\n\n### 核心初心\n\n- **M1** [global] 仅从Markdown降级读取初心\n\n### 硬约束\n\n- **C1** 不应出现\n",
            encoding="utf-8",
        )
        r = self.run_hook(self.make_payload(initialNumSteps=1))
        msg = self.injected_text(r)
        self.assertIn("仅从Markdown降级读取初心", msg)
        self.assertNotIn("不应出现", msg)

        # Malformed stdin fails open cleanly
        bad = self.run_hook({}, raw_stdin="{not-json")
        self.assertEqual(bad["injectSteps"], [])


if __name__ == "__main__":
    unittest.main()
