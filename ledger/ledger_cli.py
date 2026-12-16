#!/usr/bin/env python3
"""Maintain a workspace's lightweight working-state ledger."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile

DEFAULT_BUDGET_TOKENS = 500
SPACE_CONTEXT_SUMMARY_SOFT_LIMIT = 12000
KINDS = {
    "motivation": ("M", "核心初心"),
    "constraint": ("C", "硬约束"),
    "correction": ("X", "已纠偏项"),
    "dead_end": ("D", "已证伪死路"),
    "open_question": ("Q", "待拍板问题"),
}
LEGACY_PREFIXES = frozenset({"C", "X", "D", "Q"})
SPACE_SECTIONS = ("最新进展", "推进建议", "约定", "待定问题")
ARCHIVED_STATUSES = ("superseded", "done")
SLUG = re.compile(r"[\w-]+")
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*(?:\r?\n|\r)?$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
LOG_ITEM = re.compile(r"^( {0,3})(?:[-+*]|\d+[.)])[ \t]+\S")
GOAL_BLOCK = re.compile(r"<goal>\r?\n.*?\r?\n</goal>", re.DOTALL)


class LedgerError(Exception):
    """A user-facing ledger error."""


def estimate_tokens(text: str) -> int:
    ascii_count = sum(ord(char) < 128 for char in text)
    return math.ceil(ascii_count / 4) + len(text) - ascii_count


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def space_name(value):
    if not SLUG.fullmatch(value):
        raise argparse.ArgumentTypeError("space name must contain only letters, numbers, - or _")
    return value


def scope_name(value):
    if value == "global":
        return value
    if value.startswith("space:") and SLUG.fullmatch(value[6:]):
        return value
    raise argparse.ArgumentTypeError("scope must be global or space:<name>")


def nonblank(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("value must contain non-whitespace text")
    return value


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("soft limit must be positive")
    return number


def checked_path(directory, name):
    path = directory / name
    if path.is_symlink():
        raise LedgerError(f"Symlinks are unsupported for ledger paths: {path}")
    return path


def read_text(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return stream.read()


def write_atomic(files):
    """Stage all contents before replacing any of the destination files."""
    staged = []
    try:
        for path, contents in files:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                staged.append((temporary, path))
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
        for temporary, path in staged:
            os.replace(temporary, path)
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def new_ledger(workline):
    return {
        "schema_version": 1,
        "workline": workline,
        "updated_at": now(),
        "next_seq": {prefix: 1 for prefix, _ in KINDS.values()},
        "entries": [],
        "progress": {"baseline": "", "next_step": ""},
    }


def validate_ledger(data):
    def require(condition):
        if not condition:
            raise ValueError("invalid schema or entry data")

    require(isinstance(data, dict))
    require(type(data["schema_version"]) is int and data["schema_version"] == 1)
    require(isinstance(data["workline"], str))
    parses_timestamp = datetime.fromisoformat
    parses_timestamp(data["updated_at"].replace("Z", "+00:00"))
    prefixes = {prefix for prefix, _ in KINDS.values()}
    require(isinstance(data["next_seq"], dict) and set(data["next_seq"].keys()) in (prefixes, set(LEGACY_PREFIXES)))
    for seq in data["next_seq"].values():
        require(type(seq) is int and seq >= 1)
    require(isinstance(data["progress"], dict))
    require(all(isinstance(data["progress"][key], str) for key in ("baseline", "next_step")))
    require(isinstance(data["entries"], list))
    by_id = {}
    for entry in data["entries"]:
        kind = entry["kind"]
        prefix, _ = KINDS[kind]
        entry_id = entry["id"]
        require(prefix in data["next_seq"])
        require(re.fullmatch(prefix + r"[1-9][0-9]*", entry_id))
        require(entry_id not in by_id and int(entry_id[1:]) < data["next_seq"][prefix])
        scope_name(entry["scope"])
        require(all(isinstance(entry[key], str) for key in ("text", "source")))
        for key in ("created_at", "updated_at"):
            parses_timestamp(entry[key].replace("Z", "+00:00"))
        status = entry["status"]
        require(status in ("active", *ARCHIVED_STATUSES))
        pointer, reason = entry["superseded_by"], entry["close_reason"]
        require(isinstance(pointer, str) if status == "superseded" else pointer is None)
        require(reason is None if status == "active" else isinstance(reason, str))
        by_id[entry_id] = entry
    for entry in by_id.values():
        if entry["status"] == "superseded":
            replacement = by_id[entry["superseded_by"]]
            require(replacement["kind"] == entry["kind"] and replacement["scope"] == entry["scope"])
            require(int(replacement["id"][1:]) > int(entry["id"][1:]))


def load_ledger(directory):
    path = checked_path(directory, "ledger.json")
    try:
        data = json.loads(read_text(path))
        validate_ledger(data)
        data["next_seq"].setdefault("M", 1)
    except FileNotFoundError:
        raise LedgerError("Ledger is missing. Run init first.") from None
    except (ValueError, KeyError, TypeError, AttributeError, argparse.ArgumentTypeError) as error:
        raise LedgerError(f"Corrupted ledger.json: {error}") from error
    return data


def active_entries(data, space=None, *, filter_scope=False):
    scopes = {"global", f"space:{space}"} if space is not None else {"global"}
    return [
        entry for entry in data["entries"]
        if entry["status"] == "active" and (not filter_scope or entry["scope"] in scopes)
    ]


def bullet(text):
    return "- " + "\n  ".join(text.splitlines() or [""]) + "\n"


def render_groups(entries, *, include_empty=False):
    parts = []
    for kind, (_, label) in KINDS.items():
        group = [entry for entry in entries if entry["kind"] == kind]
        if group or include_empty:
            body = "".join(
                bullet(f"**{entry['id']}** [{entry['scope']}] {entry['text']}")
                for entry in group
            )
            parts.append(f"### {label}\n\n" + (body or "- （无）\n"))
    return "\n".join(parts)


def render_progress(progress):
    return (
        "### 当前进度\n\n"
        + bullet(f"**Baseline** {progress['baseline'] or '（未填写）'}")
        + bullet(f"**Next step** {progress['next_step'] or '（未填写）'}")
    )


def render_ledger(data, space=None, *, filter_scope=False):
    entries = active_entries(data, space, filter_scope=filter_scope)
    groups = render_groups(entries)
    progress = render_progress(data["progress"])
    body = f"{groups}\n{progress}" if groups else progress
    title = " ".join(data["workline"].splitlines())
    count = 0
    while True:
        rendered = f"# {title}\n\n<!-- {count} / {DEFAULT_BUDGET_TOKENS} tokens -->\n\n{body}"
        actual = estimate_tokens(rendered)
        if actual == count:
            return rendered, count
        count = actual


def entry_time(entry):
    stamp = datetime.fromisoformat(entry["updated_at"].replace("Z", "+00:00"))
    return stamp.astimezone(timezone.utc)


def render_archive(data):
    archived = [entry for entry in reversed(data["entries"]) if entry["status"] in ARCHIVED_STATUSES]
    parts = ["# Working-State Archive\n"]
    for entry in sorted(archived, key=entry_time, reverse=True):
        detail = (
            bullet(f"**Text** {entry['text']}")
            + bullet(f"**Reason** {entry['close_reason'] or '（未填写）'}")
            + bullet(f"**superseded_by** {entry['superseded_by'] or '—'}")
        )
        if entry["source"]:
            detail += bullet(f"**Source** {entry['source']}")
        parts.append(f"## {entry['id']} · {entry['status']} · {entry['scope']}\n\n{detail}")
    return "\n".join(parts)


def save_ledger(directory, data, *, refresh_only=False, rendered=None):
    if rendered is None:
        rendered, _ = render_ledger(data)
    files = []
    if not refresh_only:
        encoded = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        files.append((checked_path(directory, "ledger.json"), encoded))
    for name, contents in (("ledger.md", rendered), ("ledger-archive.md", render_archive(data))):
        path = checked_path(directory, name)
        if not refresh_only or not path.exists() or path.read_bytes() != contents.encode("utf-8"):
            files.append((path, contents))
    write_atomic(files)


def usage(count):
    return f"{count} / {DEFAULT_BUDGET_TOKENS} tokens"


def enforce_budget(count, force):
    if count > DEFAULT_BUDGET_TOKENS and not force:
        raise LedgerError(
            f"Active ledger exceeds budget ({usage(count)}). "
            "Use close or supersede to shorten stale entries, or pass --force."
        )


def print_usage(message, count):
    print(f"{message} ({usage(count)}).")
    if count > DEFAULT_BUDGET_TOKENS:
        print("Warning: active ledger is over budget.", file=sys.stderr)


def add_entry(data, kind, scope, text, source, stamp):
    prefix, _ = KINDS[kind]
    entry_id = f"{prefix}{data['next_seq'][prefix]}"
    data["next_seq"][prefix] += 1
    entry = {
        "id": entry_id, "kind": kind, "scope": scope, "status": "active",
        "text": text, "source": source, "created_at": stamp, "updated_at": stamp,
        "superseded_by": None, "close_reason": None,
    }
    data["entries"].append(entry)
    return entry_id


def mutate(directory, data, args):
    stamp = now()
    if args.command == "add":
        for entry in active_entries(data):
            if (entry["kind"], entry["scope"], entry["text"]) == (args.kind, args.scope, args.text):
                print_usage(f"Already active as {entry['id']}", render_ledger(data)[1])
                return
        entry_id = add_entry(data, args.kind, args.scope, args.text, args.source, stamp)
        message = f"Added {entry_id}"
    elif args.command == "progress":
        updates = {key: getattr(args, key) for key in ("baseline", "next_step")}
        updates = {key: value for key, value in updates.items() if value is not None}
        if all(data["progress"][key] == value for key, value in updates.items()):
            print_usage("Progress unchanged", render_ledger(data)[1])
            return
        data["progress"].update(updates)
        message = "Updated progress"
    else:
        entry = next((item for item in active_entries(data) if item["id"] == args.id), None)
        if entry is None:
            raise LedgerError(f"No active entry with ID {args.id}.")
        entry["close_reason"] = args.reason or ""
        entry["updated_at"] = stamp
        if args.command == "supersede":
            entry_id = add_entry(data, entry["kind"], entry["scope"], args.text, args.source, stamp)
            entry.update(status="superseded", superseded_by=entry_id)
            message = f"Superseded {args.id} with {entry_id}"
        else:
            entry["status"] = "done"
            message = f"Closed {args.id}"

    rendered, count = render_ledger(data)
    if args.command != "close":
        enforce_budget(count, args.force)
    data["updated_at"] = stamp
    save_ledger(directory, data, rendered=rendered)
    print_usage(message, count)


def report_status(data, as_json):
    active = active_entries(data)
    counts = {kind: sum(entry["kind"] == kind for entry in active) for kind in KINDS}
    archived = {
        status: sum(entry["status"] == status for entry in data["entries"])
        for status in ARCHIVED_STATUSES
    }
    _, count = render_ledger(data)
    if as_json:
        print(json.dumps({
            "workline": data["workline"], "active_counts": counts, "archived_counts": archived,
            "active_tokens": count, "budget_tokens": DEFAULT_BUDGET_TOKENS,
            "over_budget": count > DEFAULT_BUDGET_TOKENS,
        }, indent=2, ensure_ascii=False))
    else:
        print(f"{data['workline']}\nActive: " + ", ".join(f"{key}={n}" for key, n in counts.items()))
        print("Archived: " + ", ".join(f"{key}={n}" for key, n in archived.items()))
        print_usage("Active ledger", count)


def inject(data, args):
    entries = active_entries(data, args.space, filter_scope=True)
    if args.format == "codex":
        groups = render_groups(entries) or "- （无有效条目）\n"
        print("## Active Working-State Motivation, Constraints & DO NOT\n\n" + groups, end="")
    else:
        print(
            "## Active Working State\n\n" + render_progress(data["progress"])
            + "\n" + render_groups(entries, include_empty=True), end=""
        )


def space_path(directory, name):
    spaces = checked_path(directory, "spaces")
    return checked_path(spaces, f"{name}.md")


def init_space(directory, name, goal):
    path = space_path(directory, name)
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        if name.endswith("-archive") and read_text(path).startswith(space_archive_header(name[:-8])):
            raise LedgerError(f"Space name conflicts with an existing archive: {name}")
        print(f"Space already exists: {name}")
        return
    headings = "\n".join(f"## {title}\n" for title in (*SPACE_SECTIONS, "进度日志"))
    write_atomic([(path, f"# {name}\n\n<goal>\n{goal}\n</goal>\n\n{headings}")])
    print(f"Initialized space: {name}")


def markdown_lines(markdown):
    """Yield offsets, lines, and optional headings outside fenced code."""
    offset = 0
    fence = None
    for line in markdown.splitlines(keepends=True):
        marker = FENCE.match(line)
        if fence:
            heading = None
            in_fence = True
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
            heading = None
            in_fence = True
        else:
            heading = HEADING.match(line)
            in_fence = False
        yield offset, line, heading, in_fence
        offset += len(line)


def space_sections(markdown):
    headings = [
        (offset, offset + len(line), heading[2])
        for offset, line, heading, _ in markdown_lines(markdown)
        if heading and len(heading[1]) <= 2
    ]
    sections = {}
    for index, (start, body, title) in enumerate(headings):
        end = headings[index + 1][0] if index + 1 < len(headings) else len(markdown)
        if title in (*SPACE_SECTIONS, "进度日志"):
            if title in sections:
                raise LedgerError(f"Duplicate Space section: {title}")
            sections[title] = (start, body, end)
    return sections


def archive_boundary(log, overflow):
    # A subheading starts a dated block. Otherwise, accept lists or paragraphs.
    lines = list(markdown_lines(log))
    markers = [(offset, len(heading[1])) for offset, _, heading, _ in lines if heading]
    if not markers:
        for offset, line, _, fenced in lines:
            item = LOG_ITEM.match(line) if not fenced else None
            if item:
                markers.append((offset, len(item[1])))
    starts = []
    if markers:
        shallowest = min(depth for _, depth in markers)
        starts = [offset for offset, depth in markers if depth == shallowest]
    if not starts:
        after_blank = False
        for offset, line, _, fenced in lines:
            if after_blank and line.strip() and not fenced:
                starts.append(offset)
            after_blank = not fenced and not line.strip()
    return next((offset for offset in starts if offset >= overflow), len(log))


def space_archive_header(name):
    return f"# {name} · 进度日志归档\n\n"


def tidy_space(directory, name, limit):
    path = space_path(directory, name)
    original = read_text(path)
    before = len(original)
    after = before
    if before > limit:
        _, start, end = space_sections(original).get("进度日志", (0, 0, 0))
        log = original[start:end]
        if log.strip():
            # Keep the blank lines directly after the heading in the Space file.
            prefix = re.match(r"(?:[ \t]*(?:\r\n|\n|\r))*", log)[0]
            start += len(prefix)
            log = log[len(prefix):]
            cut = archive_boundary(log, before - limit)
            updated = original[:start] + log[cut:] + original[end:]
            archive = checked_path(path.parent, f"{name}-archive.md")
            header = space_archive_header(name)
            history = read_text(archive) if archive.exists() else header
            if not history.startswith(header) and space_sections(history):
                raise LedgerError(f"Archive path conflicts with an existing Space: {archive.name}")
            separator = "\n\n" if history and not history.endswith("\n\n") else ""
            write_atomic([(archive, history + separator + log[:cut]), (path, updated)])
            after = len(updated)
    print(f"Space {name}: {before} → {after} characters (limit {limit}).")
    if after > limit:
        print("Warning: Space remains over the soft limit after preserving its context.", file=sys.stderr)


def reset_brief(directory, data, space):
    rendered, _ = render_ledger(data, space, filter_scope=space is not None)
    output = "## /new-bunny · Working-State Handoff\n\n" + rendered
    if space is not None:
        path = space_path(directory, space)
        if path.exists():
            markdown = read_text(path)
            sections = space_sections(markdown)
            locked = []
            goal_match = GOAL_BLOCK.search(markdown)
            if goal_match:
                locked.append(goal_match.group(0).strip())
            locked.extend(
                markdown[sections[title][0]:sections[title][2]].rstrip()
                for title in SPACE_SECTIONS if title in sections
            )
            if locked:
                output += f"\n## Space · {space}\n\n" + "\n\n".join(locked) + "\n"
    print(output, end="")


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path("."))
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "add", "supersede", "close", "progress", "status", "inject",
                 "reset-brief", "space-init", "space-tidy"):
        command = commands.add_parser(name)
        command.add_argument("--workspace", type=Path, default=argparse.SUPPRESS)
        if name in ("add", "supersede"):
            command.add_argument("--text", required=True, type=nonblank)
            command.add_argument("--source", default="")
        if name in ("add", "supersede", "progress"):
            command.add_argument("--force", action="store_true")
        if name in ("supersede", "close"):
            command.add_argument("id", metavar="ID")
            command.add_argument("--reason", type=nonblank, required=name == "close")
        if name in ("inject", "reset-brief"):
            command.add_argument("--space", type=space_name, metavar="NAME")
        if name in ("space-init", "space-tidy"):
            command.add_argument("name", type=space_name, metavar="NAME")
    commands.choices["init"].add_argument("--name", type=nonblank)
    commands.choices["add"].add_argument("--kind", choices=KINDS, required=True)
    commands.choices["add"].add_argument("--scope", type=scope_name, default="global")
    commands.choices["progress"].add_argument("--baseline")
    commands.choices["progress"].add_argument("--next-step")
    commands.choices["status"].add_argument("--json", action="store_true")
    commands.choices["inject"].add_argument("--format", choices=("codex", "prompt"), default="codex")
    commands.choices["space-init"].add_argument("--goal", required=True, type=nonblank)
    commands.choices["space-tidy"].add_argument("--soft-limit", type=positive_int,
                                                default=SPACE_CONTEXT_SUMMARY_SOFT_LIMIT)
    return parser.parse_args(argv)


def dispatch(directory, workspace, args):
    if args.command == "init":
        if checked_path(directory, "ledger.json").exists():
            data = load_ledger(directory)
            save_ledger(directory, data, refresh_only=True)
            message = f"Ledger already initialized: {data['workline']}"
        else:
            data = new_ledger(args.name or workspace.name or str(workspace))
            save_ledger(directory, data)
            message = f"Initialized ledger: {data['workline']}"
        print_usage(message, render_ledger(data)[1])
    elif args.command == "space-init":
        init_space(directory, args.name, args.goal)
    elif args.command == "space-tidy":
        tidy_space(directory, args.name, args.soft_limit)
    else:
        data = load_ledger(directory)
        if args.command == "status":
            report_status(data, args.json)
        elif args.command == "inject":
            inject(data, args)
        elif args.command == "reset-brief":
            reset_brief(directory, data, args.space)
        else:
            mutate(directory, data, args)


def main(argv=None):
    args = parse_args(argv)
    try:
        workspace = args.workspace.resolve()
        directory = checked_path(workspace, ".agent-state")
        if args.command in ("init", "space-init"):
            directory.mkdir(exist_ok=True)
        if not directory.exists():
            raise LedgerError("Workspace state is missing. Run init or space-init first.")
        # Lock the directory inode so concurrent writers share a stable lock across replacements.
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            reading = args.command in ("status", "inject", "reset-brief")
            fcntl.flock(descriptor, fcntl.LOCK_SH if reading else fcntl.LOCK_EX)
            dispatch(directory, workspace, args)
        finally:
            os.close(descriptor)
    except (LedgerError, OSError, UnicodeError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
