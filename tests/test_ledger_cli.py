"""Exercise the ledger CLI with real files and standard-library unittest."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ledger" / "ledger_cli.py"
SPEC = importlib.util.spec_from_file_location("ledger_cli", SCRIPT)
ledger_cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ledger_cli)


class LedgerCLITest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="ledger-test-", dir=ROOT)
        self.addCleanup(workspace.cleanup)
        self.workspace = Path(workspace.name)
        self.state = self.workspace / ".agent-state"
        self.ledger = self.state / "ledger.json"
        self.view = self.state / "ledger.md"
        self.archive = self.state / "ledger-archive.md"
        self.spaces = self.state / "spaces"

    def run_cli(self, *args, expected=0, workspace_first=False, default_workspace=False):
        workspace_args = ("--workspace", str(self.workspace))
        if default_workspace:
            command = args
        elif workspace_first:
            command = (*workspace_args, *args)
        else:
            command = (*args, *workspace_args)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), *command], cwd=self.workspace,
            capture_output=True, encoding="utf-8", check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def read_ledger(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    def read_status(self):
        return json.loads(self.run_cli("status", "--json").stdout)

    def add(self, kind, text, *args, **options):
        return self.run_cli("add", "--kind", kind, "--text", text, *args, **options)

    def snapshot(self):
        return {path.name: path.read_bytes() for path in (self.ledger, self.view, self.archive)}

    def test_token_estimation(self):
        for text, expected in (
            ("", 0), ("abcd", 1), ("abcde", 2), ("a中🚀b\n", 3),
            ("e\u0301", 2), ("\x7f\x80", 2), ("中文abcd中文e", 6),
        ):
            with self.subTest(text=text):
                self.assertEqual(ledger_cli.estimate_tokens(text), expected)

    def test_init_is_idempotent_and_repairs_derived_views(self):
        self.assertTrue(SCRIPT.stat().st_mode & 0o111)
        self.run_cli("init", "--name", "主线", workspace_first=True)
        contents = self.snapshot()
        self.assertIn("主线", contents["ledger.json"].decode("utf-8"))
        data = self.read_ledger()
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["workline"], "主线")
        self.assertEqual(data["next_seq"], {"M": 1, "C": 1, "X": 1, "D": 1, "Q": 1})
        self.assertEqual(data["entries"], [])
        self.assertEqual(data["progress"], {"baseline": "", "next_step": ""})

        times = {p.name: p.stat().st_mtime_ns for p in (self.ledger, self.view, self.archive)}
        result = self.run_cli("init", "--name", "ignored", default_workspace=True)
        self.assertIn("already initialized", result.stdout)
        self.assertEqual(self.snapshot(), contents)
        self.assertEqual(times, {p.name: p.stat().st_mtime_ns for p in
                                 (self.ledger, self.view, self.archive)})
        self.view.write_bytes(b"\xffstale")
        self.archive.unlink()
        self.run_cli("init")
        self.assertEqual(self.snapshot(), contents)

    def test_init_rejects_corrupt_ledger_without_rewriting_it(self):
        self.run_cli("init")
        for value in (b"{bad", b"{}", b'{"schema_version": 2}', b"\xff"):
            with self.subTest(value=value):
                self.ledger.write_bytes(value)
                before = self.snapshot()
                result = self.run_cli("init", expected=1)
                self.assertIn("Corrupted ledger.json", result.stderr)
                self.assertEqual(self.snapshot(), before)

    def test_add_deduplicates_exact_active_tuple_and_sequences_by_kind(self):
        self.run_cli("init")
        result = self.add("constraint", "保持 UTF-8\n包括换行", "--source", "会议纪要")
        self.assertIn("Added C1", result.stdout)
        before = self.snapshot()
        self.assertIn("Already active as C1", self.add("constraint", "保持 UTF-8\n包括换行",
                                                       "--source", "新来源").stdout)
        self.assertEqual(self.snapshot(), before)

        self.add("constraint", "保持 UTF-8\n包括换行", "--scope", "space:子项目")
        self.add("correction", "保持 UTF-8\n包括换行")
        self.add("dead_end", "弃用旧入口")
        self.add("open_question", "如何迁移？")
        entries = self.read_ledger()["entries"]
        self.assertEqual([entry["id"] for entry in entries], ["C1", "C2", "X1", "D1", "Q1"])
        self.assertEqual(entries[0]["text"], "保持 UTF-8\n包括换行")
        self.assertEqual(entries[0]["source"], "会议纪要")
        self.assertEqual(entries[1]["scope"], "space:子项目")
        self.assertTrue(all(entry["status"] == "active" for entry in entries))

    def test_supersede_close_and_archive_sort_by_close_time(self):
        self.run_cli("init")
        self.add("dead_end", "旧路径", "--scope", "space:Beta", "--source", "测试 A")
        created_at = self.read_ledger()["entries"][0]["created_at"]
        self.add("constraint", "首个约束")
        self.run_cli("close", "C1", "--reason", "已交付")
        result = self.run_cli("supersede", "D1", "--text", "已找到新路径", "--reason", "复验",
                              "--source", "测试 B")
        self.assertIn("Superseded D1 with D2", result.stdout)
        first, constraint, replacement = self.read_ledger()["entries"]
        self.assertEqual(first["created_at"], created_at)
        self.assertEqual((first["status"], first["superseded_by"], first["close_reason"]),
                         ("superseded", "D2", "复验"))
        self.assertEqual((constraint["status"], constraint["superseded_by"], constraint["close_reason"]),
                         ("done", None, "已交付"))
        self.assertEqual((replacement["kind"], replacement["scope"], replacement["source"]),
                         ("dead_end", "space:Beta", "测试 B"))

        active = self.view.read_text(encoding="utf-8")
        self.assertIn("已找到新路径", active)
        self.assertNotIn("旧路径", active)
        self.assertNotIn("首个约束", active)
        archive = self.archive.read_text(encoding="utf-8")
        self.assertLess(archive.index("## D1"), archive.index("## C1"))
        for phrase in ("复验", "已交付", "**superseded_by** D2", "测试 A"):
            self.assertIn(phrase, archive)

        before = self.snapshot()
        self.assertIn("No active entry", self.run_cli("close", "D1", "--reason",
                                                      "again", expected=1).stderr)
        self.run_cli("supersede", "Q99", "--text", "missing", expected=1)
        self.assertEqual(self.snapshot(), before)
        self.add("dead_end", "旧路径", "--scope", "space:Beta")
        self.assertEqual(self.read_ledger()["entries"][-1]["id"], "D3")

    def test_progress_updates_fields_individually_and_accepts_clear(self):
        self.run_cli("init")
        self.run_cli("progress", "--baseline", "基线", "--next-step", "下一步")
        self.run_cli("progress", "--next-step", "新下一步")
        self.assertEqual(self.read_ledger()["progress"], {"baseline": "基线", "next_step": "新下一步"})
        self.assertIn("基线", self.view.read_text(encoding="utf-8"))
        self.run_cli("progress", "--baseline", "")
        before = self.snapshot()
        self.run_cli("progress")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.read_ledger()["progress"], {"baseline": "", "next_step": "新下一步"})

    def test_budget_exact_boundary_and_force(self):
        self.run_cli("init")
        self.add("constraint", "字")
        remaining = 500 - self.read_status()["active_tokens"]
        self.run_cli("supersede", "C1", "--text", "字" * (remaining + 1))
        self.assertEqual(self.read_status()["active_tokens"], 500)
        rendered = self.view.read_text(encoding="utf-8")
        self.assertIn("<!-- 500 / 500 tokens -->", rendered)
        self.assertEqual(ledger_cli.estimate_tokens(rendered), 500)

        before = self.snapshot()
        error = self.add("constraint", "额外条目", expected=1).stderr
        for phrase in ("close", "supersede", "--force", "/ 500 tokens"):
            self.assertIn(phrase, error)
        self.run_cli("supersede", "C2", "--text", "字" * (remaining + 2), expected=1)
        self.run_cli("progress", "--baseline", "字" * 600, expected=1)
        self.assertEqual(self.snapshot(), before)

        forced = self.add("constraint", "额外条目", "--force")
        self.assertIn("Added C3", forced.stdout)
        self.assertIn("over budget", forced.stderr)
        self.assertTrue(self.read_status()["over_budget"])
        self.run_cli("close", "C3", "--reason", "清理")
        self.assertFalse(self.read_status()["over_budget"])
        self.assertIn("over budget", self.run_cli("supersede", "C2", "--text",
                                                  "字" * 600, "--force").stderr)
        self.assertIn("over budget", self.run_cli("progress", "--baseline",
                                                  "字" * 600, "--force").stderr)
        self.run_cli("close", "C4", "--reason", "清理仍超预算时也可关闭")
        self.assertTrue(self.read_status()["over_budget"])

    def test_status_json_counts_and_token_total(self):
        self.run_cli("init", "--name", "release")
        self.add("constraint", "current")
        self.add("correction", "before")
        self.add("open_question", "closed")
        self.run_cli("supersede", "X1", "--text", "after")
        self.run_cli("close", "Q1", "--reason", "answered")
        status = self.read_status()
        self.assertEqual(status, {
            "workline": "release",
            "active_counts": {"motivation": 0, "constraint": 1, "correction": 1, "dead_end": 0, "open_question": 0},
            "archived_counts": {"superseded": 1, "done": 1},
            "active_tokens": ledger_cli.estimate_tokens(self.view.read_text(encoding="utf-8")),
            "budget_tokens": 500,
            "over_budget": False,
        })
        self.assertIn("superseded=1, done=1", self.run_cli("status").stdout)

    def test_inject_formats_and_scope_filtering(self):
        self.run_cli("init")
        self.run_cli("progress", "--baseline", "BASE", "--next-step", "NEXT")
        self.add("constraint", "全球约束")
        self.add("correction", "甲空间纠偏", "--scope", "space:甲")
        self.add("dead_end", "乙空间死路", "--scope", "space:乙")
        self.add("open_question", "已关闭问题")
        self.run_cli("close", "Q1", "--reason", "resolved")
        codex = self.run_cli("inject", "--format", "codex", "--space", "甲").stdout
        self.assertTrue(codex.startswith("## Active Working-State Motivation, Constraints & DO NOT\n"))
        self.assertIn("全球约束", codex)
        self.assertIn("甲空间纠偏", codex)
        for phrase in ("乙空间死路", "已关闭问题", "BASE", "NEXT", "tokens"):
            self.assertNotIn(phrase, codex)

        prompt = self.run_cli("inject", "--format", "prompt", "--space", "乙").stdout
        for phrase in ("BASE", "NEXT", "全球约束", "乙空间死路", "硬约束",
                       "已纠偏项", "已证伪死路", "待拍板问题"):
            self.assertIn(phrase, prompt)
        self.assertNotIn("甲空间纠偏", prompt)
        self.assertNotIn("已关闭问题", prompt)
        global_only = self.run_cli("inject").stdout
        self.assertIn("全球约束", global_only)
        self.assertNotIn("甲空间纠偏", global_only)
        self.assertNotIn("乙空间死路", global_only)

    def test_space_init_and_tidy_preserve_crlf_locked_sections(self):
        self.run_cli("space-init", "迭代_A-2", "--goal", "完成迁移")
        path = self.spaces / "迭代_A-2.md"
        template = path.read_text(encoding="utf-8")
        self.assertIn("<goal>\n完成迁移\n</goal>", template)
        self.assertEqual([line for line in template.splitlines() if line.startswith("## ")],
                         [f"## {name}" for name in (*ledger_cli.SPACE_SECTIONS, "进度日志")])
        locked = template.partition("## 进度日志")[0]
        for name in ledger_cli.SPACE_SECTIONS:
            locked = locked.replace(f"## {name}\n", f"## {name}\n\n  保留 {name}  \n")
        prefix = (locked + "## 进度日志\n\n").replace("\n", "\r\n")
        old = "### 旧记录\r\n\r\n" + "甲" * 12000 + "\r\n\r\n#### 旧记录细节\r\n\r\n"
        newest = "### 新记录\r\n\r\n保持这条\r\n"
        path.write_bytes((prefix + old + newest).encode())
        self.run_cli("space-init", "迭代_A-2", "--goal", "duplicate")
        report = self.run_cli("space-tidy", "迭代_A-2").stdout
        self.assertIn(f"{len(prefix + old + newest)} → {len(prefix + newest)}", report)
        self.assertEqual(path.read_bytes(), (prefix + newest).encode())
        archive = self.spaces / "迭代_A-2-archive.md"
        self.assertTrue(archive.read_bytes().endswith(old.encode()))
        history = archive.read_bytes()
        self.run_cli("space-tidy", "迭代_A-2")
        self.assertEqual(archive.read_bytes(), history)

        # A second tidy appends history and preserves a following section byte for byte.
        suffix = "## 其他资料\r\n\r\n原样保留\r\n"
        next_log = "### 最末记录\r\n短记录\r\n"
        path.write_bytes((prefix + newest + next_log + suffix).encode())
        self.run_cli("space-tidy", "迭代_A-2", "--soft-limit", str(len(prefix + next_log + suffix)))
        self.assertEqual(path.read_bytes(), (prefix + next_log + suffix).encode())
        self.assertTrue(archive.read_bytes().startswith(history))
        self.assertTrue(archive.read_bytes().endswith(newest.encode()))

    def test_space_tidy_leaves_over_limit_locked_content_intact(self):
        self.run_cli("space-init", "locked", "--goal", "long goal")
        path = self.spaces / "locked.md"
        original = path.read_bytes()
        result = self.run_cli("space-tidy", "locked", "--soft-limit", "1")
        self.assertIn("remains over", result.stderr)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.spaces / "locked-archive.md").exists())

    def test_space_tidy_refuses_to_overwrite_a_space_at_the_archive_path(self):
        self.run_cli("space-init", "release", "--goal", "goal")
        self.run_cli("space-init", "release-archive", "--goal", "another space")
        path = self.spaces / "release.md"
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\n- A log entry\n")
        other = self.spaces / "release-archive.md"
        before = path.read_bytes(), other.read_bytes()
        result = self.run_cli("space-tidy", "release", "--soft-limit", "1", expected=1)
        self.assertIn("conflicts with an existing Space", result.stderr)
        self.assertEqual((path.read_bytes(), other.read_bytes()), before)

    def test_reset_brief_combines_active_ledger_and_locked_space_sections(self):
        self.run_cli("init", "--name", "重启主线")
        self.add("constraint", "通用限制")
        self.add("correction", "发版纠偏", "--scope", "space:发布")
        self.add("dead_end", "其他工作线", "--scope", "space:other")
        self.add("open_question", "已结束项")
        self.run_cli("close", "Q1", "--reason", "完成")
        self.run_cli("progress", "--baseline", "已完成构建")
        self.run_cli("space-init", "发布", "--goal", "发布服务")
        path = self.spaces / "发布.md"
        template = path.read_text(encoding="utf-8")
        path.write_text(template.replace("## 最新进展\n", "## 最新进展\n\n已通过验证\n")
                        + "\n历史日志内容\n", encoding="utf-8")

        brief = self.run_cli("reset-brief", "--space", "发布").stdout
        for phrase in ("/new-bunny", "重启主线", "通用限制", "发版纠偏", "已完成构建",
                       "<goal>\n发布服务\n</goal>", "已通过验证", *ledger_cli.SPACE_SECTIONS):
            self.assertIn(phrase, brief)
        for phrase in ("其他工作线", "已结束项", "进度日志", "历史日志内容"):
            self.assertNotIn(phrase, brief)
        self.assertIn(self.view.read_text(encoding="utf-8"), self.run_cli("reset-brief").stdout)
        self.assertIn("通用限制", self.run_cli("reset-brief", "--space", "missing").stdout)

    def test_rejects_unsafe_space_names_scopes_and_symlinks(self):
        self.run_cli("init")
        for name in ("..", "../outside", "foo/bar", "foo\\bar", "a..b", "bad space"):
            with self.subTest(name=name):
                self.run_cli("space-init", name, "--goal", "goal", expected=2)
                self.run_cli("space-tidy", name, expected=2)
                self.run_cli("inject", "--space", name, expected=2)
                self.run_cli("reset-brief", "--space", name, expected=2)
                self.add("constraint", "text", "--scope", f"space:{name}", expected=2)
        self.assertFalse(self.spaces.exists())
        self.assertEqual(self.read_ledger()["entries"], [])
        self.spaces.mkdir()
        target = self.workspace / "target.md"
        target.write_text("keep", encoding="utf-8")
        (self.spaces / "link.md").symlink_to(target)
        error = self.run_cli("space-tidy", "link", expected=1)
        self.assertIn("Symlinks are unsupported", error.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_motivation_renders_first_and_loads_legacy_ledger(self):
        self.run_cli("init", "--name", "legacy")
        data = self.read_ledger()
        del data["next_seq"]["M"]
        self.ledger.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.add("constraint", "工程底线")
        added = self.add("motivation", "不可妥协的产品灵魂", "--source", "user")
        self.assertIn("Added M1", added.stdout)
        self.add("motivation", "单任务核心反差钩子", "--scope", "space:video1")

        active = self.view.read_text(encoding="utf-8")
        self.assertLess(active.index("### 核心初心"), active.index("### 硬约束"))
        self.assertLess(active.index("**M1**"), active.index("**C1**"))

        codex = self.run_cli("inject", "--format", "codex", "--space", "video1").stdout
        self.assertLess(codex.index("不可妥协的产品灵魂"), codex.index("工程底线"))
        self.assertIn("单任务核心反差钩子", codex)
        self.assertNotIn("单任务核心反差钩子", self.run_cli("inject", "--format", "codex").stdout)

    def test_atomic_replace_failure_cleans_temporary_files(self):
        self.run_cli("init")
        before = self.snapshot()
        with patch.object(ledger_cli.os, "replace", side_effect=OSError("simulated replace error")):
            with self.assertRaisesRegex(OSError, "simulated"):
                ledger_cli.write_atomic([(self.view, "replacement")])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({path.name for path in self.state.iterdir()}, set(before))


if __name__ == "__main__":
    unittest.main()
