#!/usr/bin/env python3
"""Low-token, fail-open PreInvocation hook for Project/Task/Session Motivation Re-anchoring.

Zero-cost when idle:
- Returns empty immediately (<2ms, 0 tokens) if neither workspace `.agent-state/ledger.{json,md}`
  active motivation entries (`M*`) nor session `<artifactDirectoryPath>/scratch/motivation_anchor.md`
  exist.

Fires strictly at 4 high-value, debounced moments:
1. `cold_start` (invocationNum == 0, once per conversation): surfaces Project/Task `M*` + Session anchor.
2. `compaction` (any invocationNum, once per new `CHECKPOINT` in `transcript.jsonl`): immediately
   re-pins the Motivation anchor right after context compaction.
3. `critique_guard` (invocationNum == 0, >=8 steps cooldown): when user input signals local rework /
   negative feedback, re-pins Motivation + warns against sacrificing core soul to satisfy local fixes.
4. `horizon` (invocationNum == 0, >=55 steps since last anchor): gentle recitation after long loops.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

EMPTY_INVOCATION = {"injectSteps": [], "terminationBehavior": ""}

HORIZON_STEPS = 55
CRITIQUE_COOLDOWN_STEPS = 8
UPDATE_COOLDOWN_STEPS = 12
MAX_SESSION_ANCHOR_CHARS = 520
MAX_PROJECT_ITEMS = 6
MAX_ITEM_CHARS = 220
TRANSCRIPT_TAIL_INIT_BYTES = 131072  # 128 KiB tail scan on first initialization

CHECKPOINT_NEEDLE = b'"CHECKPOINT"'

# Local negative feedback / rework signals where models tend to overcorrect and drop core motivation.
CRITIQUE_RE = re.compile(
    r"(太假|好假|假笑|拉完了|配不上|太僵尸|僵硬|不对|不行|偏离|初衷|反差|太丑|不好看|"
    r"没内容|动作太少|还是有变化|还是会变|变了|穿帮|炸了|改回|再优化|重新反思|重做|重跑|"
    r"别丢|别删|别砍|蒙蔽|懵了|何意味|"
    r"off[- ]?track|wrong direction|lost the point|too fake|still broken|revert|overcorrect)",
    re.IGNORECASE,
)

# Short casual acknowledgements that should never trigger critique_guard or horizon noise.
CASUAL_ACK_RE = re.compile(
    r"^(好的?|行吧?|可以|同意|确认|明白|收到|嗯+|哦+|哈哈+|谢谢|多谢|不错|牛|绝了|"
    r"ok|yes|no|sure|thanks|thx|done|选[abc123])[！!。.~～，,\s]*$",
    re.IGNORECASE,
)


def safe_cid(payload: dict) -> str | None:
    cid = payload.get("conversationId")
    if isinstance(cid, str) and 0 < len(cid) <= 128 and cid not in (".", ".."):
        if cid.isascii() and all(c.isalnum() or c in "-_." for c in cid):
            return cid
    return None


def _safe_int(val: object, default: int = 0) -> int:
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


def artifact_dir(payload: dict) -> Path | None:
    value = payload.get("artifactDirectoryPath")
    if isinstance(value, str) and "\x00" not in value and os.path.isabs(value):
        path = Path(value)
        try:
            if not path.is_symlink() and not (path / "scratch").is_symlink():
                return path
        except (OSError, ValueError):
            return None
    return None


def state_file_path(payload: dict, cid: str) -> Path:
    art = artifact_dir(payload)
    try:
        if art is not None and art.is_dir():
            scratch = art / "scratch"
            if not scratch.is_symlink():
                return scratch / ".motivation_reanchor_state.json"
    except (OSError, ValueError):
        pass
    return Path(tempfile.gettempdir()) / f"agy_motivation_reanchor_{os.getuid()}_{cid}.json"


def candidate_workspaces(payload: dict) -> list[Path]:
    """Return deduplicated workspace roots (checking workspacePaths and walking up from cwd)."""
    roots: list[Path] = []
    seen: set[str] = set()

    def add_root(candidate: Path) -> None:
        try:
            resolved = str(candidate.resolve())
            if resolved not in seen and candidate.is_dir():
                seen.add(resolved)
                roots.append(Path(resolved))
        except (OSError, ValueError):
            return

    ws_list = payload.get("workspacePaths")
    if isinstance(ws_list, list):
        for raw in ws_list:
            if isinstance(raw, str) and raw and "\x00" not in raw and os.path.isabs(raw):
                add_root(Path(raw))

    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd and "\x00" not in cwd and os.path.isabs(cwd):
        cur = Path(cwd)
        try:
            is_cur_dir = cur.is_dir()
        except (OSError, ValueError):
            is_cur_dir = False
        if is_cur_dir:
            # Walk up to repo root (.git) or .agent-state, capped at 6 levels.
            for depth in range(6):
                try:
                    if (cur / ".agent-state").is_dir() or (cur / ".git").exists():
                        add_root(cur)
                        break
                except (OSError, ValueError):
                    break
                if depth == 0:
                    add_root(cur)
                parent = cur.parent
                if parent == cur:
                    break
                cur = parent
    return roots


def compact_text(text: str, limit: int) -> str:
    cleaned = " ".join(line.strip() for line in text.splitlines() if line.strip())
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def read_workspace_motivations(workspace: Path) -> list[str]:
    """Read active motivation (`M*`) entries from `.agent-state/ledger.json` (fallback `ledger.md`)."""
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
            ws_name = compact_text(str(data.get("workline") or workspace.name), 32)
            for entry in data["entries"]:
                if not isinstance(entry, dict):
                    continue
                if entry.get("kind") == "motivation" and entry.get("status") == "active":
                    eid = str(entry.get("id") or "M")
                    scope = str(entry.get("scope") or "global")
                    text = compact_text(str(entry.get("text") or ""), MAX_ITEM_CHARS)
                    if not text:
                        continue
                    if scope == "global":
                        global_items.append(f"- [{ws_name}·{eid}] {text}")
                    else:
                        task_items.append(f"- [{ws_name}·{eid}·{scope}] {text}")
            return (global_items + task_items)[:MAX_PROJECT_ITEMS]

    # Fallback: parse `### 核心初心` section in ledger.md
    ledger_md = state_dir / "ledger.md"
    if ledger_md.is_file() and not ledger_md.is_symlink():
        try:
            lines = ledger_md.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return []
        in_section = False
        items = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("### "):
                in_section = "核心初心" in stripped
                continue
            if in_section and stripped.startswith("- "):
                items.append("- " + compact_text(stripped[2:], MAX_ITEM_CHARS))
                if len(items) >= MAX_PROJECT_ITEMS:
                    break
        return items
    return []


def read_session_anchor(payload: dict) -> str:
    art = artifact_dir(payload)
    if art is None:
        return ""
    anchor_file = art / "scratch" / "motivation_anchor.md"
    if not anchor_file.is_file() or anchor_file.is_symlink():
        return ""
    try:
        raw = anchor_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""
    if not raw:
        return ""
    # Strip markdown H1/H2 title noise and keep tight compact lines
    kept = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("<!--"):
            continue
        kept.append(s)
    joined = "\n".join(kept)
    if len(joined) > MAX_SESSION_ANCHOR_CHARS:
        joined = joined[: MAX_SESSION_ANCHOR_CHARS - 1].rstrip() + "…"
    return joined


def scan_transcript_checkpoints(
    transcript_raw: object, prev_offset: int, prev_checkpoint_step: int
) -> tuple[int, int]:
    """Incrementally scan `transcript.jsonl` for newly appended `CHECKPOINT` compaction steps."""
    if not isinstance(transcript_raw, str) or "\x00" in transcript_raw or not os.path.isabs(transcript_raw):
        return prev_offset, prev_checkpoint_step
    path = Path(transcript_raw)
    try:
        if path.is_symlink():
            return prev_offset, prev_checkpoint_step
        st = path.stat()
    except (OSError, ValueError):
        return prev_offset, prev_checkpoint_step
    size = st.st_size
    if size <= 0:
        return 0, prev_checkpoint_step

    if prev_offset < 0:
        # First visit: only inspect tail chunk to establish baseline checkpoint without scanning huge files.
        read_start = max(0, size - TRANSCRIPT_TAIL_INIT_BYTES)
    elif prev_offset > size:
        # File truncated/rotated.
        read_start = 0
    elif prev_offset == size:
        return prev_offset, prev_checkpoint_step
    else:
        read_start = prev_offset

    latest_step = prev_checkpoint_step
    try:
        with path.open("rb") as stream:
            stream.seek(read_start)
            if read_start > 0 and prev_offset < 0:
                # Align to next newline when starting mid-file on initial tail scan.
                stream.readline()
            chunk = stream.read()
            new_offset = stream.tell()
    except (OSError, ValueError):
        return prev_offset, prev_checkpoint_step

    if CHECKPOINT_NEEDLE in chunk:
        for raw_line in chunk.splitlines():
            if CHECKPOINT_NEEDLE not in raw_line:
                continue
            try:
                rec = json.loads(raw_line.decode("utf-8", errors="ignore"))
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("type") == "CHECKPOINT":
                step_val = rec.get("step_index")
                if isinstance(step_val, int) and not isinstance(step_val, bool) and step_val > latest_step:
                    latest_step = step_val
    return new_offset, latest_step


def build_message(reason: str, project_items: list[str], session_anchor: str) -> str:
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


def process_pre_invocation(payload: dict) -> dict:
    # 1. Collect available anchors (fast O(1) stat/read; 0 tokens if none exist).
    project_items: list[str] = []
    for ws in candidate_workspaces(payload):
        project_items.extend(read_workspace_motivations(ws))
        if len(project_items) >= MAX_PROJECT_ITEMS:
            project_items = project_items[:MAX_PROJECT_ITEMS]
            break
    session_anchor = read_session_anchor(payload)

    if not project_items and not session_anchor:
        return EMPTY_INVOCATION

    cid = safe_cid(payload) or "default"
    step_idx = _safe_int(payload.get("initialNumSteps"), 0)
    inv_num = _safe_int(payload.get("invocationNum"), 0)
    raw_input = payload.get("lastUserInput")
    user_text = raw_input.strip() if isinstance(raw_input, str) else ""
    in_hash = hashlib.sha1(user_text.encode("utf-8")).hexdigest()[:16] if user_text else ""

    project_blob = "\n".join(project_items)
    project_hash = hashlib.sha1(project_blob.encode("utf-8")).hexdigest()[:16]
    anchor_hash = hashlib.sha1(f"{project_blob}\n---\n{session_anchor}".encode("utf-8")).hexdigest()[:16]

    sp = state_file_path(payload, cid)
    sp.parent.mkdir(parents=True, exist_ok=True)
    lock_path = sp.with_suffix(".lock")

    with lock_path.open("a", encoding="utf-8") as lock_stream:
        fcntl.flock(lock_stream, fcntl.LOCK_EX)
        try:
            state = json.loads(sp.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except (FileNotFoundError, ValueError, OSError):
            state = {}

        initialized = bool(state.get("initialized"))
        prev_offset = _safe_int(state.get("transcript_offset"), -1)
        prev_cp_step = _safe_int(state.get("last_seen_checkpoint"), -1)
        last_reanchored_cp = _safe_int(state.get("last_reanchored_checkpoint"), -1)
        last_injected_step = _safe_int(state.get("last_injected_step"), -1)
        last_anchor_hash = str(state.get("last_anchor_hash", ""))
        last_project_hash = str(state.get("last_project_hash", ""))
        last_critique_hash = str(state.get("last_critique_hash", ""))

        new_offset, latest_cp_step = scan_transcript_checkpoints(
            payload.get("transcriptPath"), prev_offset, prev_cp_step
        )

        reason = ""
        # Mid-turn first observation: initialize transcript watermark silently without injecting mid-turn.
        # If only a fresh session anchor appeared mid-turn (the agent just wrote it), treat it as fresh
        # so the very next turn doesn't awkwardly echo back what was just written 2 steps ago.
        if not initialized and inv_num > 0:
            state.update({
                "initialized": True,
                "transcript_offset": new_offset,
                "last_seen_checkpoint": latest_cp_step,
                "last_reanchored_checkpoint": latest_cp_step,
            })
            if session_anchor and not project_items:
                state.update({
                    "last_injected_step": step_idx,
                    "last_anchor_hash": anchor_hash,
                    "last_project_hash": project_hash,
                })
            _atomic_write_json(sp, state)
            return EMPTY_INVOCATION

        # Trigger 1: Genuine post-compaction re-anchor (allowed at any invocationNum, strictly once per CHECKPOINT).
        if (
            initialized
            and latest_cp_step > last_reanchored_cp
            and latest_cp_step > last_injected_step
        ):
            reason = "compaction"
        elif inv_num == 0:
            is_slash_cmd = user_text.startswith("/")
            is_casual = bool(user_text and CASUAL_ACK_RE.match(user_text))

            # Trigger 2: First turn of conversation with an active anchor (cold start).
            if last_injected_step < 0:
                if not is_slash_cmd:
                    reason = "cold_start"
            # Trigger 3: Negative feedback / local rework critique guard.
            elif (
                user_text
                and not is_slash_cmd
                and not is_casual
                and CRITIQUE_RE.search(user_text)
                and in_hash != last_critique_hash
                and (step_idx - last_injected_step) >= CRITIQUE_COOLDOWN_STEPS
            ):
                reason = "critique_guard"
            # Trigger 4: Long step horizon recitation.
            elif (
                not is_slash_cmd
                and not is_casual
                and (step_idx - last_injected_step) >= HORIZON_STEPS
            ):
                reason = "horizon"
            # Trigger 5: External/cross-turn anchor update (project M* changed, or session anchor updated after cooldown).
            elif not is_slash_cmd and anchor_hash != last_anchor_hash:
                if (project_hash != last_project_hash and bool(project_items)) or (
                    (step_idx - last_injected_step) >= UPDATE_COOLDOWN_STEPS
                ):
                    reason = "anchor_updated"

        state["initialized"] = True
        state["transcript_offset"] = new_offset
        state["last_seen_checkpoint"] = latest_cp_step

        if not reason:
            _atomic_write_json(sp, state)
            return EMPTY_INVOCATION

        message = build_message(reason, project_items, session_anchor)
        state.update({
            "last_injected_step": step_idx,
            "last_reanchored_checkpoint": max(last_reanchored_cp, latest_cp_step),
            "last_anchor_hash": anchor_hash,
            "last_project_hash": project_hash,
            "last_reason": reason,
        })
        if reason == "critique_guard":
            state["last_critique_hash"] = in_hash
        _atomic_write_json(sp, state)

        return {
            "injectSteps": [{"systemMessage": {"systemMessage": message}}],
            "terminationBehavior": "",
        }


def _atomic_write_json(path: Path, data: dict) -> None:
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


def main() -> None:
    event = sys.argv[2] if len(sys.argv) >= 3 and sys.argv[1] == "--event" else ""
    try:
        payload = json.load(sys.stdin)
        if not event:
            event = str(payload.get("hookEventName", ""))
        if event == "PreInvocation":
            res = process_pre_invocation(payload)
        else:
            res = EMPTY_INVOCATION
    except Exception:
        res = EMPTY_INVOCATION
    print(json.dumps(res, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
