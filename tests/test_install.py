"""Unit tests for scripts/install.py dual-client installer and hooks.json merger."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

INSTALL = Path(__file__).resolve().parents[1] / "scripts" / "install.py"


class InstallerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mot-install-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.agy = self.root / "agy-config"
        self.codex = self.root / "codex-home"
        self.agy.mkdir()
        self.codex.mkdir()

    def run_install(self, *args: str) -> str:
        proc = subprocess.run(
            [sys.executable, str(INSTALL), "--agy-config", str(self.agy), "--codex-home", str(self.codex), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_preserves_existing_hooks_and_agents_md_and_is_idempotent(self):
        # Seed pre-existing hooks.json in both Antigravity and Codex
        (self.agy / "hooks.json").write_text(
            json.dumps({"skill-auto-router": {"PreInvocation": [{"type": "command", "command": "echo keep"}]}}, indent=2),
            encoding="utf-8",
        )
        (self.codex / "hooks.json").write_text(
            json.dumps({
                "hooks": {
                    "SessionStart": [{"matcher": "startup|resume", "hooks": [{"type": "command", "command": "python3 /keep/labtree.py"}]}],
                    "Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "python3 /keep/labtree.py"}]}],
                }
            }, indent=2),
            encoding="utf-8",
        )
        (self.codex / "AGENTS.md").write_text("# Existing Codex Rules\n\nKeep this untouched.\n", encoding="utf-8")

        # Dry run makes zero writes
        dry = self.run_install("--all", "--dry-run")
        self.assertIn("would", dry)
        self.assertFalse((self.agy / "rules" / "motivation-anchor.md").exists())
        self.assertFalse((self.codex / "hooks" / "motivation_reanchor.py").exists())

        # Real install
        out1 = self.run_install("--all")
        self.assertIn("installed", out1)
        self.assertTrue((self.agy / "rules" / "motivation-anchor.md").is_file())
        self.assertTrue((self.agy / "hooks" / "motivation_reanchor.py").is_file())
        self.assertTrue((self.codex / "hooks" / "motivation_reanchor.py").is_file())

        agy_hooks = json.loads((self.agy / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("skill-auto-router", agy_hooks)
        self.assertIn("motivation-reanchor", agy_hooks)

        codex_hooks = json.loads((self.codex / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(codex_hooks["hooks"]["SessionStart"]), 2)  # labtree + motivation
        self.assertEqual(len(codex_hooks["hooks"]["UserPromptSubmit"]), 1)
        self.assertEqual(len(codex_hooks["hooks"]["PreCompact"]), 1)
        self.assertEqual(len(codex_hooks["hooks"]["Stop"]), 1)  # labtree untouched

        agents = (self.codex / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Keep this untouched.", agents)
        self.assertIn("<!-- motivation-anchor:start -->", agents)
        self.assertIn("<!-- motivation-anchor:end -->", agents)

        # Second run is 100% idempotent
        out2 = self.run_install("--all")
        self.assertTrue(all(line.startswith("unchanged:") for line in out2.strip().splitlines()), out2)
        codex_hooks_2 = json.loads((self.codex / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(codex_hooks_2, codex_hooks)


if __name__ == "__main__":
    unittest.main()
