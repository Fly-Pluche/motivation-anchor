"""Fuzz, concurrency, symlink/traversal boundary, and oversized-input tests for motivation-anchor."""

from __future__ import annotations

import concurrent.futures
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
LEDGER_SCRIPT = ROOT / "ledger" / "ledger_cli.py"
AGY_HOOK = ROOT / "hooks" / "antigravity_motivation_reanchor.py"
CODEX_HOOK = ROOT / "hooks" / "codex_motivation_reanchor.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ledger_mod = _load_module("ledger_cli", LEDGER_SCRIPT)
agy_mod = _load_module("antigravity_motivation_reanchor", AGY_HOOK)
codex_mod = _load_module("codex_motivation_reanchor", CODEX_HOOK)


class FuzzAndConcurrencyTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="ma-fuzz-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = self.root / "repo"
        self.ws.mkdir()
        self.art = self.root / "brain" / "conv-fuzz-001"
        self.art.mkdir(parents=True)
        self.transcript = self.art / ".system_generated" / "logs" / "transcript.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.tmpdir = self.root / "tmp"
        self.tmpdir.mkdir()
        self.env = {**os.environ, "TMPDIR": str(self.tmpdir)}

    def run_ledger(self, *args: str, expected: int = 0) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [sys.executable, str(LEDGER_SCRIPT), *args, "--workspace", str(self.ws)],
            cwd=self.ws,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, expected, proc.stdout + proc.stderr)
        return proc

    def run_agy(self, payload: object, *, raw_stdin: str | None = None) -> dict:
        stdin_text = raw_stdin if raw_stdin is not None else json.dumps(payload, ensure_ascii=False)
        proc = subprocess.run(
            [sys.executable, str(AGY_HOOK), "--event", "PreInvocation"],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def run_codex(
        self, payload: object, *, raw_stdin: str | None = None, extra_env: dict[str, str] | None = None
    ) -> dict:
        stdin_text = raw_stdin if raw_stdin is not None else json.dumps(payload, ensure_ascii=False)
        env = {**self.env, **(extra_env or {})}
        proc = subprocess.run(
            [sys.executable, str(CODEX_HOOK)],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def write_ledger_raw(self, entries: list[dict], workline: str = "FuzzRepo") -> None:
        state_dir = self.ws / ".agent-state"
        state_dir.mkdir(exist_ok=True)
        (state_dir / "ledger.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "workline": workline,
                    "updated_at": "2026-12-16T00:00:00+00:00",
                    "next_seq": {"M": 500, "C": 500, "X": 1, "D": 1, "Q": 1},
                    "entries": entries,
                    "progress": {"baseline": "", "next_step": ""},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    # ── 1. Concurrent ledger_cli.py & hook invocations ─────────────────────────

    def test_concurrent_ledger_cli_invocations_preserve_all_entries(self) -> None:
        self.run_ledger("init", "--name", "ConcurrencyTest")
        n_writers = 8
        barrier = threading.Barrier(n_writers)

        def write_worker(idx: int) -> tuple[int, int]:
            barrier.wait(timeout=15)
            p1 = self.run_ledger("add", "--kind", "motivation", "--text", f"Keep core soul #{idx}")
            p2 = self.run_ledger("add", "--kind", "constraint", "--text", f"Hard constraint #{idx}")
            st = self.run_ledger("status", "--json")
            self.assertIn("active_tokens", json.loads(st.stdout))
            return p1.returncode, p2.returncode

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_writers) as pool:
            results = list(pool.map(write_worker, range(n_writers)))

        self.assertTrue(all(rc1 == 0 and rc2 == 0 for rc1, rc2 in results))
        ledger = json.loads((self.ws / ".agent-state" / "ledger.json").read_text(encoding="utf-8"))
        m_ids = sorted(e["id"] for e in ledger["entries"] if e["kind"] == "motivation")
        c_ids = sorted(e["id"] for e in ledger["entries"] if e["kind"] == "constraint")
        self.assertEqual(m_ids, [f"M{i}" for i in range(1, n_writers + 1)])
        self.assertEqual(c_ids, [f"C{i}" for i in range(1, n_writers + 1)])
        md_text = (self.ws / ".agent-state" / "ledger.md").read_text(encoding="utf-8")
        self.assertIn("### 核心初心", md_text)
        self.assertIn("### 硬约束", md_text)

    def test_concurrent_hook_invocations_cold_start_only_fires_once(self) -> None:
        self.write_ledger_raw([
            {"id": "M1", "kind": "motivation", "scope": "global", "status": "active", "text": "Concurrent soul anchor"},
        ])
        n_calls = 6
        barrier = threading.Barrier(n_calls)

        def call_agy(idx: int) -> str:
            barrier.wait(timeout=15)
            res = self.run_agy({
                "conversationId": "conv-race-01",
                "workspacePaths": [str(self.ws)],
                "cwd": str(self.ws),
                "artifactDirectoryPath": str(self.art),
                "transcriptPath": str(self.transcript),
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "initialNumSteps": 1,
                "lastUserInput": f"Concurrent turn {idx}",
            })
            steps = res["injectSteps"]
            return steps[0]["systemMessage"]["systemMessage"] if steps else ""

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_calls) as pool:
            agy_msgs = list(pool.map(call_agy, range(n_calls)))
        self.assertEqual(sum(1 for m in agy_msgs if m), 1)

        barrier2 = threading.Barrier(n_calls)

        def call_codex(idx: int) -> str:
            barrier2.wait(timeout=15)
            res = self.run_codex({
                "hook_event_name": "SessionStart",
                "session_id": "codex-race-01",
                "cwd": str(self.ws),
                "source": "startup",
            })
            return res.get("hookSpecificOutput", {}).get("additionalContext", "")

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_calls) as pool:
            codex_msgs = list(pool.map(call_codex, range(n_calls)))
        self.assertEqual(sum(1 for m in codex_msgs if m), 1)

    # ── 2. Malformed JSONL compaction events & fail-open hook fuzzing ──────────

    def test_malformed_jsonl_compaction_events_and_tail_rotation(self) -> None:
        self.write_ledger_raw([
            {"id": "M1", "kind": "motivation", "scope": "global", "status": "active", "text": "Survive malformed checkpoints"},
        ])
        # Write >160 KiB noise so initial tail scan (128 KiB) must align to newline cleanly
        noise_line = json.dumps({"step_index": 1, "type": "TOOL", "content": "x" * 1000}) + "\n"
        self.transcript.write_bytes((noise_line * 170).encode("utf-8"))

        # Cold start initializes transcript watermark silently
        r1 = self.run_agy({
            "conversationId": "conv-malformed-cp",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "transcriptPath": str(self.transcript),
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "initialNumSteps": 5,
            "lastUserInput": "Start",
        })
        self.assertIn("会话启动", r1["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Append corrupt UTF-8, invalid JSON, non-dict JSON, bool/string/negative step_index CHECKPOINTs
        with self.transcript.open("ab") as fh:
            fh.write(b"\xff\xfe{not-utf8-or-json\n")
            fh.write(b'["CHECKPOINT", 999]\n')
            fh.write(b'{"type": "CHECKPOINT", "step_index": true}\n')
            fh.write(b'{"type": "CHECKPOINT", "step_index": "99"}\n')
            fh.write(b'{"type": "CHECKPOINT", "step_index": null}\n')
            fh.write(b'{"type": "CHECKPOINT", "step_index": -3}\n')

        # None of those malformed CHECKPOINT records should trigger compaction
        r_bad = self.run_agy({
            "conversationId": "conv-malformed-cp",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "transcriptPath": str(self.transcript),
            "hookEventName": "PreInvocation",
            "invocationNum": 1,
            "initialNumSteps": 10,
        })
        self.assertEqual(r_bad["injectSteps"], [])

        # Now append a valid CHECKPOINT -> fires immediately
        with self.transcript.open("ab") as fh:
            fh.write((json.dumps({"step_index": 20, "type": "CHECKPOINT"}) + "\n").encode("utf-8"))

        r_good = self.run_agy({
            "conversationId": "conv-malformed-cp",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "transcriptPath": str(self.transcript),
            "hookEventName": "PreInvocation",
            "invocationNum": 2,
            "initialNumSteps": 21,
        })
        self.assertIn("压缩后自动回锚", r_good["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Corrupt state file + rotated/truncated transcript recovers safely
        state_file = self.art / "scratch" / ".motivation_reanchor_state.json"
        state_file.write_text('{"initialized": true, "transcript_offset": "bad", "last_seen_checkpoint": true}', encoding="utf-8")
        self.transcript.write_bytes((json.dumps({"step_index": 35, "type": "CHECKPOINT"}) + "\n").encode("utf-8"))

        r_rot = self.run_agy({
            "conversationId": "conv-malformed-cp",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "transcriptPath": str(self.transcript),
            "hookEventName": "PreInvocation",
            "invocationNum": 1,
            "initialNumSteps": 36,
        })
        self.assertIn("压缩后自动回锚", r_rot["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_hooks_fail_open_on_malformed_payloads_and_corrupt_state(self) -> None:
        self.write_ledger_raw([
            {"id": "M1", "kind": "motivation", "scope": "global", "status": "active", "text": "Fail-open test"},
        ])
        for raw in ("", "   ", "[]", "null", '"str"', "123", "{bad-json"):
            self.assertEqual(self.run_agy({}, raw_stdin=raw)["injectSteps"], [])
            self.assertEqual(self.run_codex({}, raw_stdin=raw), {})

        # Non-numeric fields in payload must not crash direct function calls either
        res_agy = agy_mod.process_pre_invocation({
            "conversationId": "conv-direct-fuzz",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "transcriptPath": "/nonexistent/with\x00null/transcript.jsonl",
            "initialNumSteps": "not-an-int",
            "invocationNum": "not-an-int",
            "lastUserInput": 12345,
        })
        self.assertIn("injectSteps", res_agy)

        res_codex = codex_mod.handle_event({
            "hook_event_name": "UserPromptSubmit",
            "session_id": "codex-direct-fuzz",
            "cwd": "/path/with\x00null",
            "workspace_roots": [str(self.ws)],
            "prompt": ["not", "a", "string"],
        })
        self.assertIn("hookSpecificOutput", res_codex)

        # Unknown event returns {}
        self.assertEqual(
            self.run_codex({"hook_event_name": "UnknownEvent", "session_id": "s1", "cwd": str(self.ws)}),
            {},
        )

    # ── 3. Symlink & path-traversal boundaries ─────────────────────────────────

    def test_ledger_cli_symlink_and_path_traversal_boundaries(self) -> None:
        outside = self.root / "outside_secret.md"
        outside.write_text("DO NOT TOUCH", encoding="utf-8")

        # Symlinked .agent-state directory must be rejected
        state_dir = self.ws / ".agent-state"
        outside_dir = self.root / "outside_dir"
        outside_dir.mkdir()
        state_dir.symlink_to(outside_dir)
        res = self.run_ledger("init", expected=1)
        self.assertIn("Symlinks are unsupported", res.stderr)
        self.assertEqual(list(outside_dir.iterdir()), [])
        state_dir.unlink()

        # Real .agent-state with symlinked ledger.json / ledger.md / spaces/
        self.run_ledger("init", "--name", "SymlinkGuard")
        for target_name in ("ledger.json", "ledger.md", "ledger-archive.md"):
            victim = state_dir / target_name
            backup = victim.read_bytes()
            victim.unlink()
            victim.symlink_to(outside)
            err = self.run_ledger("add", "--kind", "motivation", "--text", "Should fail", expected=1)
            self.assertIn("Symlinks are unsupported", err.stderr)
            self.assertEqual(outside.read_text(encoding="utf-8"), "DO NOT TOUCH")
            victim.unlink()
            victim.write_bytes(backup)

        # Traversal space names rejected by CLI parser (and null-byte names rejected in-process)
        for bad_space in ("..", "../outside", "a/b", "a\\b", "a..b", "space name"):
            self.run_ledger("space-init", bad_space, "--goal", "nope", expected=2)
            self.run_ledger("add", "--kind", "constraint", "--text", "nope", "--scope", f"space:{bad_space}", expected=2)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                ledger_mod.main(["space-init", "bad\x00name", "--goal", "nope", "--workspace", str(self.ws)])
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(outside.read_text(encoding="utf-8"), "DO NOT TOUCH")

    def test_hooks_ignore_symlinks_and_unsafe_paths_and_ids(self) -> None:
        secret = self.root / "secret_ledger.json"
        secret.write_text(
            json.dumps({
                "entries": [
                    {"id": "M1", "kind": "motivation", "scope": "global", "status": "active", "text": "LEAKED_FROM_SYMLINK"}
                ]
            }),
            encoding="utf-8",
        )
        state_dir = self.ws / ".agent-state"
        state_dir.mkdir()
        (state_dir / "ledger.json").symlink_to(secret)

        # Symlinked scratch/ and symlinked motivation_anchor.md must never be followed
        scratch = self.art / "scratch"
        outside_scratch = self.root / "outside_scratch"
        outside_scratch.mkdir()
        scratch.symlink_to(outside_scratch)

        secret_anchor = self.root / "secret_anchor.md"
        secret_anchor.write_text("SECRET_ANCHOR_SHOULD_NOT_LOAD", encoding="utf-8")
        (outside_scratch / "motivation_anchor.md").write_text("SECRET_VIA_SCRATCH_SYMLINK", encoding="utf-8")

        res = self.run_agy({
            "conversationId": "../../etc/passwd",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "initialNumSteps": 1,
            "lastUserInput": "Check symlink isolation",
        })
        self.assertEqual(res["injectSteps"], [])
        self.assertEqual(
            [p.name for p in outside_scratch.iterdir()],
            ["motivation_anchor.md"],
        )

        # Codex hook ignores symlinked ledger.json & symlinked CODEX_MOTIVATION_ANCHOR & relative/null anchor path
        anchor_link = self.root / "anchor_link.md"
        anchor_link.symlink_to(secret_anchor)
        for bad_env in (str(anchor_link), "relative/anchor.md"):
            out = self.run_codex(
                {"hook_event_name": "SessionStart", "session_id": "../bad/id", "cwd": str(self.ws), "source": "startup"},
                extra_env={"CODEX_MOTIVATION_ANCHOR": bad_env},
            )
            self.assertEqual(out, {})
        with patch.object(codex_mod.os, "environ", {"CODEX_MOTIVATION_ANCHOR": "/tmp/bad\x00anchor.md", "TMPDIR": str(self.tmpdir)}):
            self.assertEqual(
                codex_mod.handle_event({"hook_event_name": "SessionStart", "session_id": "../bad/id", "cwd": str(self.ws), "source": "startup"}),
                {},
            )

    # ── 4. Oversized ledger inputs ─────────────────────────────────────────────

    def test_oversized_ledger_inputs_and_bounded_hook_rendering(self) -> None:
        self.run_ledger("init", "--name", "OversizedTest")
        before = (self.ws / ".agent-state" / "ledger.json").read_bytes()
        huge_text = "超长测试内容" * 3000  # 18,000 chars

        # Without --force, oversized entry fails closed without mutating disk
        err = self.run_ledger("add", "--kind", "motivation", "--text", huge_text, expected=1)
        self.assertIn("exceeds budget", err.stderr)
        self.assertEqual((self.ws / ".agent-state" / "ledger.json").read_bytes(), before)

        # With --force, ledger writes cleanly and remains readable
        forced = self.run_ledger("add", "--kind", "motivation", "--text", huge_text, "--force")
        self.assertIn("Added M1", forced.stdout)
        self.assertIn("over budget", forced.stderr)
        status = json.loads(self.run_ledger("status", "--json").stdout)
        self.assertTrue(status["over_budget"])
        self.assertEqual(status["active_counts"]["motivation"], 1)

        # Also test massive 250-entry ledger + oversized 10KB session anchor in both hooks
        entries = [
            {
                "id": f"M{i}",
                "kind": "motivation",
                "scope": "global" if i % 2 == 0 else f"space:t{i}",
                "status": "active",
                "text": f"Soul #{i}: " + ("Z" * 1500),
            }
            for i in range(1, 251)
        ]
        self.write_ledger_raw(entries, workline="HugeWorkline" * 10)
        scratch = self.art / "scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "motivation_anchor.md").write_text("Session line\n" * 600, encoding="utf-8")

        agy_res = self.run_agy({
            "conversationId": "conv-oversized-01",
            "workspacePaths": [str(self.ws)],
            "cwd": str(self.ws),
            "artifactDirectoryPath": str(self.art),
            "hookEventName": "PreInvocation",
            "invocationNum": 0,
            "initialNumSteps": 1,
            "lastUserInput": "Check bounds",
        })
        agy_msg = agy_res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertLessEqual(len(agy_msg), 2600)
        self.assertIn("[Session 锚点]", agy_msg)
        self.assertEqual(sum(1 for ln in agy_msg.splitlines() if ln.startswith("- [HugeWorkline")), 6)

        codex_anchor = self.root / "huge_codex_anchor.md"
        codex_anchor.write_text("Codex line\n" * 600, encoding="utf-8")
        codex_res = self.run_codex(
            {"hook_event_name": "SessionStart", "session_id": "codex-oversized-01", "cwd": str(self.ws), "source": "startup"},
            extra_env={"CODEX_MOTIVATION_ANCHOR": str(codex_anchor)},
        )
        codex_msg = codex_res["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(codex_msg), 2600)
        self.assertEqual(sum(1 for ln in codex_msg.splitlines() if ln.startswith("- [HugeWorkline")), 6)


if __name__ == "__main__":
    unittest.main()
