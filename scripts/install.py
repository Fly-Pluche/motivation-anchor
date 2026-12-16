#!/usr/bin/env python3
"""Idempotent installer/syncer for Motivation Anchor (Antigravity + Codex CLI).

Safely syncs:
- Antigravity (`~/.gemini/config`):
  - `rules/motivation-anchor.md`
  - `hooks/motivation_reanchor.py` + merges `motivation-reanchor` into `hooks.json`
  - `skills/working-state-ledger/scripts/ledger_cli.py` (when that skill directory exists)
- Codex CLI (`~/.codex`):
  - `hooks/motivation_reanchor.py` + merges `SessionStart` / `UserPromptSubmit` / `PreCompact`
    into `hooks.json` (preserving all existing hooks)
  - Appends/updates the `<!-- motivation-anchor:start --> ... <!-- motivation-anchor:end -->`
    section in `AGENTS.md` without touching any other section.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CODEX_START_MARKER = "<!-- motivation-anchor:start -->"
CODEX_END_MARKER = "<!-- motivation-anchor:end -->"
CODEX_MARKER_RE = re.compile(
    re.escape(CODEX_START_MARKER) + r"[\s\S]*?" + re.escape(CODEX_END_MARKER),
    re.MULTILINE,
)


def _atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(text)
            stream.flush()
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _copy_executable(src: Path, dst: Path, dry_run: bool) -> str:
    content = src.read_text(encoding="utf-8")
    if dst.is_file() and dst.read_text(encoding="utf-8") == content and (dst.stat().st_mode & 0o111):
        return f"unchanged: {dst}"
    if not dry_run:
        _atomic_write_text(dst, content, mode=0o755)
    return f"{'would update' if dry_run else 'installed'}: {dst}"


def _copy_text(src: Path, dst: Path, dry_run: bool) -> str:
    content = src.read_text(encoding="utf-8")
    if dst.is_file() and dst.read_text(encoding="utf-8") == content:
        return f"unchanged: {dst}"
    if not dry_run:
        _atomic_write_text(dst, content)
    return f"{'would update' if dry_run else 'installed'}: {dst}"


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def install_antigravity(agy_config: Path, *, dry_run: bool = False) -> list[str]:
    actions: list[str] = []
    actions.append(
        _copy_text(
            REPO_ROOT / "rules" / "antigravity-motivation-anchor.md",
            agy_config / "rules" / "motivation-anchor.md",
            dry_run,
        )
    )
    actions.append(
        _copy_executable(
            REPO_ROOT / "hooks" / "antigravity_motivation_reanchor.py",
            agy_config / "hooks" / "motivation_reanchor.py",
            dry_run,
        )
    )

    # Sync ledger CLI if working-state-ledger skill is present
    ledger_dst = agy_config / "skills" / "working-state-ledger" / "scripts" / "ledger_cli.py"
    if ledger_dst.parent.is_dir():
        actions.append(_copy_executable(REPO_ROOT / "ledger" / "ledger_cli.py", ledger_dst, dry_run))

    # Merge hooks.json cleanly
    hooks_json = agy_config / "hooks.json"
    cfg = _load_json(hooks_json)
    desired = {
        "PreInvocation": [
            {
                "type": "command",
                "command": "python3 ./hooks/motivation_reanchor.py --event PreInvocation",
                "timeout": 5,
            }
        ]
    }
    if cfg.get("motivation-reanchor") == desired:
        actions.append(f"unchanged: {hooks_json}")
    else:
        cfg["motivation-reanchor"] = desired
        if not dry_run:
            _atomic_write_text(hooks_json, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
        actions.append(f"{'would merge' if dry_run else 'merged'}: {hooks_json}")
    return actions


def _codex_has_command(entries: list, needle: str) -> bool:
    for item in entries:
        if not isinstance(item, dict):
            continue
        for h in item.get("hooks", []):
            if isinstance(h, dict) and needle in str(h.get("command", "")):
                return True
    return False


def install_codex(codex_home: Path, *, dry_run: bool = False) -> list[str]:
    actions: list[str] = []
    hook_dst = (codex_home / "hooks" / "motivation_reanchor.py").resolve()
    actions.append(
        _copy_executable(
            REPO_ROOT / "hooks" / "codex_motivation_reanchor.py",
            hook_dst,
            dry_run,
        )
    )

    # Merge ~/.codex/hooks.json cleanly without clobbering existing hooks (e.g. labtree)
    hooks_json = codex_home / "hooks.json"
    cfg = _load_json(hooks_json)
    hooks_root = cfg.setdefault("hooks", {})
    if not isinstance(hooks_root, dict):
        raise ValueError(f"Expected 'hooks' object in {hooks_json}")

    cmd = f"python3 {hook_dst}"
    desired_events = {
        "SessionStart": {
            "matcher": "startup|resume|compact",
            "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
        },
        "UserPromptSubmit": {
            "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
        },
        "PreCompact": {
            "matcher": "*",
            "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
        },
    }

    changed = False
    for event_name, block in desired_events.items():
        current = hooks_root.setdefault(event_name, [])
        if not isinstance(current, list):
            raise ValueError(f"Expected list for hooks.{event_name} in {hooks_json}")
        if not _codex_has_command(current, "motivation_reanchor.py"):
            current.append(block)
            changed = True

    if not changed:
        actions.append(f"unchanged: {hooks_json}")
    else:
        if not dry_run:
            _atomic_write_text(hooks_json, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
        actions.append(f"{'would merge' if dry_run else 'merged'}: {hooks_json}")

    # Sync delimited section in ~/.codex/AGENTS.md
    agents_md = codex_home / "AGENTS.md"
    snippet = (REPO_ROOT / "rules" / "codex-agents-snippet.md").read_text(encoding="utf-8").strip()
    existing = agents_md.read_text(encoding="utf-8") if agents_md.is_file() else ""
    if CODEX_MARKER_RE.search(existing):
        updated = CODEX_MARKER_RE.sub(lambda _: snippet, existing, count=1)
    elif existing:
        sep = "\n\n" if not existing.endswith("\n\n") else ""
        if not existing.endswith("\n"):
            sep = "\n\n"
        elif existing.endswith("\n") and not existing.endswith("\n\n"):
            sep = "\n"
        updated = existing + sep + snippet + "\n"
    else:
        updated = snippet + "\n"

    if updated == existing:
        actions.append(f"unchanged: {agents_md}")
    else:
        if not dry_run:
            _atomic_write_text(agents_md, updated)
        actions.append(f"{'would update' if dry_run else 'updated'}: {agents_md}")

    return actions


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--antigravity", action="store_true", help="Install/sync Antigravity rule & hook")
    parser.add_argument("--codex", action="store_true", help="Install/sync Codex CLI rule & hook")
    parser.add_argument("--all", action="store_true", help="Install/sync both Antigravity and Codex CLI (default)")
    parser.add_argument("--agy-config", type=Path, default=Path.home() / ".gemini" / "config")
    parser.add_argument("--codex-home", type=Path, default=Path.home() / ".codex")
    parser.add_argument("--dry-run", action="store_true", help="Show planned actions without modifying files")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    run_agy = args.antigravity or args.all or (not args.antigravity and not args.codex)
    run_codex = args.codex or args.all or (not args.antigravity and not args.codex)

    lines: list[str] = []
    if run_agy:
        lines.extend(install_antigravity(args.agy_config.expanduser(), dry_run=args.dry_run))
    if run_codex:
        lines.extend(install_codex(args.codex_home.expanduser(), dry_run=args.dry_run))
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
