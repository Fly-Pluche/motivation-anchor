#!/usr/bin/env python3
"""Zero-dependency lifecycle hook for Codex CLI Motivation Re-anchoring.

Compatible with Codex CLI (`~/.codex/hooks.json`) and Claude Code (`~/.claude/settings.json`).

Events handled:
- `SessionStart` (`startup|resume|compact`): surfaces Project/Task `M*` motivations + optional
  session anchor via `hookSpecificOutput.additionalContext`. On `compact`, emits a dedicated
  post-compaction re-anchor banner.
- `PreCompact`: records an ephemeral compaction latch (`pending_compaction = True`) under
  `<tempdir>/motivation-anchor-codex-<uid>/` (zero repo pollution, returns `{}` so it never
  emits unsupported `additionalContext`).
- `UserPromptSubmit`:
  1. Immediately re-anchors if `PreCompact` fired since the last injection.
  2. Cold-start fallback if `SessionStart` was skipped or an anchor was newly added.
  3. Negative-feedback / local-rework critique guard (`CRITIQUE_RE`, debounced + cooldown)
     warning the model not to delete core motivation to satisfy a local fix.
  4. Long-horizon recitation every `HORIZON_TURNS` turns.
  5. Syncs updated `M*` anchors across turns.

Invariants:
- Strictly zero-cost (`{}`) when neither workspace `.agent-state/ledger.{json,md}` active `M*`
  nor a session anchor file exists.
- Strictly read-only against business repos; zero external dependencies; fail-open on all errors.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

HORIZON_TURNS = 12
CRITIQUE_COOLDOWN_TURNS = 2
UPDATE_COOLDOWN_TURNS = 3
MAX_PROJECT_ITEMS = 6
MAX_ITEM_CHARS = 220
MAX_SESSION_ANCHOR_CHARS = 520

CRITIQUE_RE = re.compile(
    r"(太假|好假|假笑|拉完了|配不上|太僵尸|僵硬|不对|不行|偏离|初衷|反差|太丑|不好看|"
    r"没内容|动作太少|还是有变化|还是会变|变了|穿帮|炸了|改回|再优化|重新反思|重做|重跑|"
    r"别丢|别删|别砍|蒙蔽|懵了|何意味|"
    r"off[- ]?track|wrong direction|lost the point|too fake|still broken|revert|overcorrect)",
    re.IGNORECASE,
)

CASUAL_ACK_RE = re.compile(
    r"^(好的?|行吧?|可以|同意|确认|明白|收到|嗯+|哦+|哈哈+|谢谢|多谢|不错|牛|绝了|"
    r"ok|yes|no|sure|thanks|thx|done|选[abc123])[！!。.~～，,\s]*$",
    re.IGNORECASE,
)


def _state_dir() -> Path:
    uid = os.getuid() if hasattr(os, "getuid") else 0
    base = Path(tempfile.gettempdir()) / f"motivation-anchor-codex-{uid}"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def _safe_id(raw: Any) -> str:
    val = str(raw or "").strip()
    if val and len(val) <= 128 and val not in (".", "..") and val.isascii():
        if all(c.isalnum() or c in "-_." for c in val):
            return val
    return hashlib.sha1(val.encode("utf-8", errors="ignore")).hexdigest()[:16] if val else "default"


def _tracker_path(sid: str, repo_key: str) -> Path:
    digest = hashlib.sha1(f"{sid}:{repo_key}".encode("utf-8")).hexdigest()[:20]
    return _state_dir() / f"state_{digest}.json"


@contextlib.contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a", encoding="utf-8") as stream:
        if fcntl is not None:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _save_state(path: Path, data: dict[str, Any]) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            tmp_path = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _compact_text(text: str, limit: int) -> str:
    cleaned = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        try:
            return int(val)
        except ValueError:
            return default
    return default


def _find_workspaces(payload: dict[str, Any]) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def add(p: Path) -> None:
        try:
            resolved = str(p.resolve())
            if resolved not in seen and p.is_dir():
                seen.add(resolved)
                roots.append(Path(resolved))
        except (OSError, ValueError):
            return

    for key in ("workspace_roots", "workspaceRoots", "workspacePaths"):
        raw_list = payload.get(key)
        if isinstance(raw_list, list):
            for item in raw_list:
                if isinstance(item, str) and item and "\x00" not in item and os.path.isabs(item):
                    add(Path(item))

    cwd = payload.get("cwd") or os.getcwd()
    if isinstance(cwd, str) and cwd and "\x00" not in cwd and os.path.isabs(cwd):
        cur = Path(cwd)
        try:
            is_cur_dir = cur.is_dir()
        except (OSError, ValueError):
            is_cur_dir = False
        if is_cur_dir:
            for depth in range(6):
                try:
                    if (cur / ".agent-state").is_dir() or (cur / ".git").exists():
                        add(cur)
                        break
                except (OSError, ValueError):
                    break
                if depth == 0:
                    add(cur)
                parent = cur.parent
                if parent == cur:
                    break
                cur = parent
    return roots


def _read_workspace_motivations(workspace: Path) -> list[str]:
    state_dir = workspace / ".agent-state"
    if not state_dir.is_dir() or state_dir.is_symlink():
        return []

    ledger_json = state_dir / "ledger.json"
    if ledger_json.is_file() and not ledger_json.is_symlink():
        try:
            data = json.loads(ledger_json.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            data = None
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            global_items: list[str] = []
            task_items: list[str] = []
            ws_name = _compact_text(str(data.get("workline") or workspace.name), 32)
            for entry in data["entries"]:
                if not isinstance(entry, dict):
                    continue
                if entry.get("kind") == "motivation" and entry.get("status") == "active":
                    eid = str(entry.get("id") or "M")
                    scope = str(entry.get("scope") or "global")
                    text = _compact_text(str(entry.get("text") or ""), MAX_ITEM_CHARS)
                    if not text:
                        continue
                    if scope == "global":
                        global_items.append(f"- [{ws_name}·{eid}] {text}")
                    else:
                        task_items.append(f"- [{ws_name}·{eid}·{scope}] {text}")
            return (global_items + task_items)[:MAX_PROJECT_ITEMS]

    ledger_md = state_dir / "ledger.md"
    if ledger_md.is_file() and not ledger_md.is_symlink():
        try:
            lines = ledger_md.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return []
        in_section = False
        items: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("### "):
                in_section = "核心初心" in stripped
                continue
            if in_section and stripped.startswith("- "):
                items.append("- " + _compact_text(stripped[2:], MAX_ITEM_CHARS))
                if len(items) >= MAX_PROJECT_ITEMS:
                    break
        return items
    return []


def _read_session_anchor(sid: str) -> str:
    candidates: list[Path] = []
    env_path = os.environ.get("CODEX_MOTIVATION_ANCHOR")
    if env_path and "\x00" not in env_path and os.path.isabs(env_path):
        candidates.append(Path(env_path))
    candidates.append(_state_dir() / f"anchor_{sid}.md")

    for anchor_file in candidates:
        try:
            is_reg = anchor_file.is_file() and not anchor_file.is_symlink()
        except (OSError, ValueError):
            continue
        if is_reg:
            try:
                raw = anchor_file.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                continue
            if not raw:
                continue
            kept = [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("<!--")]
            joined = "\n".join(kept)
            if len(joined) > MAX_SESSION_ANCHOR_CHARS:
                joined = joined[: MAX_SESSION_ANCHOR_CHARS - 1].rstrip() + "…"
            return joined
    return ""


def _build_message(reason: str, project_items: list[str], session_anchor: str) -> str:
    header_map = {
        "cold_start": "[Motivation-Anchor · 会话启动] 本工作区核心初心（高于局部工程洁癖与单一旧文档快照）：",
        "compaction": "[Motivation-Reanchor · 压缩后自动回锚] 上下文刚压缩，立刻核对不可妥协的核心初心：",
        "critique_guard": (
            "[Motivation-Reanchor · 返修防削足适履] 检测到局部负向反馈：默认只改实现方式，"
            "严禁靠删除/降级下方核心初心或爽点来换取指标通过；确需动大前提须先向用户显式确认："
        ),
        "horizon": "[Motivation-Reanchor · 长程防漂移复述] 推进长任务前再次核对核心初心：",
        "anchor_updated": "[Motivation-Reanchor · 初心锚点已更新] 同步最新核心初心：",
    }
    lines = [header_map.get(reason, "[Motivation-Reanchor] 核对核心初心：")]
    if project_items:
        lines.extend(project_items)
    if session_anchor:
        lines.append("- [Session 锚点] " + session_anchor.replace("\n", " | "))
    return "\n".join(lines)


def _extract_prompt(payload: dict[str, Any]) -> str:
    for key in ("prompt", "user_prompt", "userPrompt", "lastUserInput", "message"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _emit(payload: dict[str, Any]) -> int:
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0


def _emit_context(event_name: str, text: str) -> int:
    return _emit({
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": text,
        }
    })


def handle_event(payload: dict[str, Any]) -> dict[str, Any]:
    event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "").strip()
    if event not in ("SessionStart", "UserPromptSubmit", "PreCompact"):
        return {}

    sid = _safe_id(payload.get("session_id") or payload.get("sessionId") or "default")
    workspaces = _find_workspaces(payload)
    repo_key = str(workspaces[0]) if workspaces else "no-workspace"

    # PreCompact: record compaction latch silently (never emit additionalContext on PreCompact).
    if event == "PreCompact":
        tpath = _tracker_path(sid, repo_key)
        with _file_lock(tpath):
            state = _load_state(tpath)
            state["pending_compaction"] = True
            state["updated_ts"] = time.time()
            _save_state(tpath, state)
        return {}

    project_items: list[str] = []
    for ws in workspaces:
        project_items.extend(_read_workspace_motivations(ws))
        if len(project_items) >= MAX_PROJECT_ITEMS:
            project_items = project_items[:MAX_PROJECT_ITEMS]
            break
    session_anchor = _read_session_anchor(sid)

    if not project_items and not session_anchor:
        return {}

    project_blob = "\n".join(project_items)
    project_hash = hashlib.sha1(project_blob.encode("utf-8")).hexdigest()[:16]
    anchor_hash = hashlib.sha1(f"{project_blob}\n---\n{session_anchor}".encode("utf-8")).hexdigest()[:16]

    tpath = _tracker_path(sid, repo_key)
    with _file_lock(tpath):
        state = _load_state(tpath)
        turn_count = _safe_int(state.get("turn_count"), 0)
        last_injected_turn = _safe_int(state.get("last_injected_turn"), -1)
        pending_compaction = bool(state.get("pending_compaction", False))
        last_anchor_hash = str(state.get("last_anchor_hash", ""))
        last_project_hash = str(state.get("last_project_hash", ""))
        last_critique_hash = str(state.get("last_critique_hash", ""))

        reason = ""
        if event == "SessionStart":
            source = str(payload.get("source") or payload.get("trigger") or "").strip().lower()
            if source == "compact" or pending_compaction:
                reason = "compaction"
            elif last_injected_turn < 0 or anchor_hash != last_anchor_hash:
                reason = "cold_start"
        elif event == "UserPromptSubmit":
            turn_count += 1
            state["turn_count"] = turn_count
            user_text = _extract_prompt(payload)
            in_hash = hashlib.sha1(user_text.encode("utf-8")).hexdigest()[:16] if user_text else ""
            is_slash = user_text.startswith("/")
            is_casual = bool(user_text and CASUAL_ACK_RE.match(user_text))

            if pending_compaction:
                reason = "compaction"
            elif last_injected_turn < 0:
                if not is_slash:
                    reason = "cold_start"
            elif (
                user_text
                and not is_slash
                and not is_casual
                and CRITIQUE_RE.search(user_text)
                and in_hash != last_critique_hash
                and (turn_count - last_injected_turn) >= CRITIQUE_COOLDOWN_TURNS
            ):
                reason = "critique_guard"
            elif (
                not is_slash
                and not is_casual
                and (turn_count - last_injected_turn) >= HORIZON_TURNS
            ):
                reason = "horizon"
            elif not is_slash and anchor_hash != last_anchor_hash:
                if (project_hash != last_project_hash and bool(project_items)) or (
                    (turn_count - last_injected_turn) >= UPDATE_COOLDOWN_TURNS
                ):
                    reason = "anchor_updated"

        if not reason:
            state["updated_ts"] = time.time()
            _save_state(tpath, state)
            return {}

        message = _build_message(reason, project_items, session_anchor)
        state.update({
            "turn_count": turn_count,
            "last_injected_turn": turn_count,
            "pending_compaction": False,
            "last_anchor_hash": anchor_hash,
            "last_project_hash": project_hash,
            "last_reason": reason,
            "updated_ts": time.time(),
        })
        if reason == "critique_guard":
            user_text = _extract_prompt(payload)
            state["last_critique_hash"] = hashlib.sha1(user_text.encode("utf-8")).hexdigest()[:16]
        _save_state(tpath, state)

    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": message,
        }
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return _emit({})
        out = handle_event(payload)
        return _emit(out)
    except Exception:
        return _emit({})


if __name__ == "__main__":
    raise SystemExit(main())
