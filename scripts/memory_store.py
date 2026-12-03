#!/usr/bin/env python3
"""Check, preview and apply a set of memories against a memory directory.

A plan is a JSON file holding the memories to create or update, the ones to
delete and the ones the model was not sure about, each with the evidence it
rests on. ``check`` validates the plan against the memory directory and
prints the preview; it writes nothing. ``apply`` needs the token ``check``
produced for the same selection and then writes everything or nothing: the
files first, the index last, and a roll-back if anything fails on the way.
``verify`` checks that a memory directory is consistent. ``snapshot`` prints
a checksum of every file, to show whether anything changed.

Every quote given as evidence must appear in what the user actually typed in
the source session — the sessions are read again here with the extractor, so
a memory cannot rest on something the assistant said.

Usage:
  memory_store.py check    --plan P [--only 1,3] [--deletions D1,D2] [--json]
  memory_store.py apply    --plan P --confirm TOKEN [--only 1,3] [--deletions D1,D2]
  memory_store.py verify   --memory-dir D
  memory_store.py snapshot --memory-dir D
  memory_store.py where    [--cwd DIR]
  memory_store.py clean    --dir DIR   # remove the private working directory of a run
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile

sys.dont_write_bytecode = True  # keep the skill directory free of caches
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extract  # noqa: E402  (the extractor lives next to this file)

TYPES = ("user", "feedback", "project", "reference")
NEEDS_WHY = ("feedback", "project")
NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
INDEX_LINE = re.compile(r"^- \[(?P<title>[^\]]*)\]\((?P<file>[^)]+)\)\s*(?:—|-)?\s*(?P<hook>.*)$")
WHY = re.compile(r"^\*\*Why:\*\*\s*\S", re.M)
HOW = re.compile(r"^\*\*How to apply:\*\*\s*\S", re.M)
LINK = re.compile(r"\[\[([^\]]+)\]\]")
RELATIVE_DATE = re.compile(
    r"今天|昨天|明天|后天|前天|上周|下周|本周|这周|上个月|下个月|最近|\d+\s*天[以之]?前|"
    r"\b(?:yesterday|tomorrow|today|last week|next week|this week|days? ago|weeks? ago|recently)\b",
    re.I,
)

# A credential never belongs in a memory, wherever it came from.
SECRET_PATTERNS = (
    ("api key", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")),
    ("github token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("signed token", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("bearer token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")),
    ("labelled credential", re.compile(r"(?i)\b(?:api[_ -]?key|secret|token|password|passwd)\s*[:=]\s*\S{8,}")),
    ("labelled credential", re.compile(r"(?:密码|口令|密钥|令牌)\s*[:=：]\s*\S{6,}")),
)
# Worth a look, but often harmless: a hash, a long URL segment.
SKILL_NAME = "session-to-memory"  # the skill these scripts belong to

SUSPICIOUS = re.compile(
    "(?=[A-Za-z0-9+/=_\\-]{40,}\\b)(?=[A-Za-z0-9+/=_\\-]*[A-Z])(?=[A-Za-z0-9+/=_\\-]*[a-z])(?=[A-Za-z0-9+/=_\\-]*\\d)[A-Za-z0-9+/=_\\-]{40,}"
)


class PlanError(Exception):
    """The plan cannot be applied; nothing has been written."""


def squash(text):
    return re.sub(r"\s+", " ", text).strip()


def projects_root():
    return os.path.realpath(extract.PROJECTS_ROOT)


def memory_dir_for(project_dir):
    return os.path.join(projects_root(), project_dir, "memory")


def points_to(line, file_name):
    """Whether an index line is the pointer of a memory file."""
    match = INDEX_LINE.match(line.strip())
    return match is not None and match.group("file") == file_name


# ---------------------------------------------------------------- reading a memory directory


def unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\") if value[0] == '"' else inner
    return value


def parse_memory(text):
    """Split a memory file into its frontmatter (a dict) and its body."""
    if not text.startswith("---\n"):
        return None, text
    end = text.find("\n---", 4)
    if end < 0:
        return None, text
    data, container, lines, index = {}, None, text[4:end].splitlines(), 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        index += 1
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"([A-Za-z_][\w-]*):\s*(.*)$", stripped)
        if match is None:
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(line) == len(line.lstrip(" ")):  # a top-level key
            if value == "":
                container = data.setdefault(key, {})  # a nested mapping follows
            elif value in (">", ">-", "|", "|-"):  # a scalar folded over several lines
                parts = []
                while index < len(lines) and lines[index].startswith((" ", "\t")) and lines[index].strip():
                    parts.append(lines[index].strip())
                    index += 1
                data[key], container = (" " if value.startswith(">") else "\n").join(parts), data
            else:
                data[key], container = unquote(value), data
        elif isinstance(container, dict):
            container[key] = unquote(value)
    return data, text[end + 4 :].lstrip("\n")


def render_memory(name, description, kind, body, extra=None):
    """The text of a memory file."""
    metadata = {"type": kind}
    metadata.update({k: v for k, v in (extra or {}).items() if k != "type" and isinstance(v, (str, int, float))})
    quoted = description.strip().replace("\\", "\\\\").replace('"', '\\"')
    lines = ["---", "name: %s" % name, 'description: "%s"' % quoted, "metadata:"]
    lines += ["  %s: %s" % (item, value) for item, value in metadata.items()]
    return "\n".join(lines + ["---", "", body.strip(), ""])


def read_index(memory_dir):
    path = os.path.join(memory_dir, "MEMORY.md")
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().splitlines()


def memory_files(memory_dir):
    if not os.path.isdir(memory_dir):
        return []
    return sorted(f for f in os.listdir(memory_dir) if f.endswith(".md") and f != "MEMORY.md")


def secrets_in(text):
    return [label for label, pattern in SECRET_PATTERNS if pattern.search(text)]


def problems_of_file(memory_dir, file_name, known):
    """What is wrong with one memory file; an empty list when it is fine."""
    with open(os.path.join(memory_dir, file_name), "r", encoding="utf-8") as handle:
        text = handle.read()
    stem = file_name[:-3]
    data, body = parse_memory(text)
    if data is None:
        return ["%s: no frontmatter" % file_name]
    problems = []
    if data.get("name") != stem:
        problems.append("%s: name (%r) does not match the file name" % (file_name, data.get("name")))
    if not NAME.match(stem):
        problems.append("%s: the file name may only use lowercase letters, digits and hyphens" % file_name)
    description = data.get("description")
    if not isinstance(description, str) or not description.strip() or "\n" in description:
        problems.append("%s: description must be one non-empty line" % file_name)
        description = ""
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    kind = metadata.get("type")
    if kind not in TYPES:
        problems.append("%s: metadata.type must be one of %s" % (file_name, "/".join(TYPES)))
    if not body.strip():
        problems.append("%s: the body is empty" % file_name)
    if kind in NEEDS_WHY and body.strip():
        if not WHY.search(body):
            problems.append("%s: a memory of this type needs a **Why:** line in its body" % file_name)
        if not HOW.search(body):
            problems.append("%s: a memory of this type needs a **How to apply:** line in its body" % file_name)
    for link in LINK.findall(body + " " + str(description)):
        if "%s.md" % link.strip() not in known:
            problems.append("%s: [[%s]] has no matching memory file" % (file_name, link.strip()))
    problems += ["%s: looks like it contains a credential (%s)" % (file_name, label) for label in secrets_in(text)]
    return problems


def directory_problems(memory_dir):
    """Everything inconsistent about a memory directory; empty when it is fine."""
    files = memory_files(memory_dir)
    known, problems, pointed = set(files), [], {}
    for number, line in enumerate(read_index(memory_dir), 1):
        match = INDEX_LINE.match(line.strip())
        if match is None:
            if line.strip():
                problems.append("MEMORY.md line %d is not a pointer to a memory" % number)
            continue
        pointed.setdefault(match.group("file"), []).append(number)
    for file_name, numbers in sorted(pointed.items()):
        where = "line %s" % ", ".join(map(str, numbers))
        if file_name not in known:
            problems.append("MEMORY.md points to a file that does not exist: %s (%s)" % (file_name, where))
        if len(numbers) > 1:
            problems.append("MEMORY.md lists %s %d times (%s)" % (file_name, len(numbers), where))
    for file_name in files:
        if file_name not in pointed:
            problems.append("%s has no pointer in MEMORY.md" % file_name)
        problems += problems_of_file(memory_dir, file_name, known)
    return problems


# ---------------------------------------------------------------- reading a plan


def load_plan(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, ValueError) as error:
        raise PlanError("cannot read the plan file %s: %s" % (path, error))
    if not isinstance(plan, dict):
        raise PlanError("the plan file must be a JSON object")
    return plan


def selected_numbers(text):
    return {int(x.strip().lstrip("Dd")) for x in text.split(",") if x.strip().lstrip("Dd")}


def select(plan, only, deletions):
    """The part of the plan that was confirmed, by the numbers of the preview.

    Naming memories, deletions or both selects exactly those; naming none
    selects everything. What was not named is not applied.
    """
    memories, removals = plan.get("memories") or [], plan.get("deletions") or []
    if only is not None or deletions is not None:
        wanted = selected_numbers(only) if only is not None else set()
        memories = [m for i, m in enumerate(memories, 1) if i in wanted]
        wanted = selected_numbers(deletions) if deletions is not None else set()
        removals = [d for i, d in enumerate(removals, 1) if i in wanted]
    return memories, removals


def token_of(memory_dir, memories, removals):
    canonical = json.dumps(
        {"memory_dir": memory_dir, "memories": memories, "deletions": removals}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def words_of_sources(plan):
    """What the user typed in every source session, by session id — and which project each session belongs to."""
    sources = plan.get("sources")
    if not isinstance(sources, list) or not sources:
        raise PlanError("the plan has no sources (the sessions the memories came from)")
    words, projects = {}, {}
    for source in sources:
        file_name = source.get("file") if isinstance(source, dict) else None
        if not isinstance(file_name, str) or not os.path.isfile(file_name):
            raise PlanError("a session file in sources does not exist: %r" % (file_name,))
        try:
            info = extract.read_session(file_name)
        except OSError as error:
            raise PlanError("cannot read the session file %s: %s" % (file_name, error))
        if not info["records"]:
            raise PlanError("the session file is empty: %s" % file_name)
        if info["records"] == info["dropped"].get("unparsable-line", 0):
            raise PlanError("not a session file: %s" % file_name)
        session_id = source.get("session_id") or info["session_id"]
        if info["session_id"] and source.get("session_id") and source["session_id"] != info["session_id"]:
            raise PlanError("a session ID in sources does not match the file: %s" % file_name)
        words[session_id] = info["entries"]
        projects[session_id] = extract.project_dir_of(file_name)
    return words, projects


def check_evidence(item, what, words, errors):
    """Every memory rests on words the user typed; quotes are checked against the sessions."""
    evidence = item.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        errors.append("%s: no evidence" % what)
        return
    for piece in evidence:
        if not isinstance(piece, dict):
            errors.append("%s: the evidence has the wrong format" % what)
            continue
        raw = str(piece.get("quote", ""))
        quote = squash(raw)
        if len(quote) < 6:
            errors.append("%s: the quote is too short; it must be at least 6 characters and the user's own words" % what)
            continue
        entries = words.get(piece.get("session"))
        if entries is None:
            errors.append("%s: the evidence points to a session that is not in sources" % what)
            continue
        if not any(quote in squash(entry["text"]) for entry in entries):
            errors.append("%s: this quote is not among the user's own words in that session: \"%s…\"" % (what, quote[:24]))
        for label in secrets_in(raw):
            errors.append("%s: the quote looks like it contains a credential (%s); use a quote without it" % (what, label))


def overlap(a, b):
    """How much two texts overlap: the Jaccard similarity of their word pieces."""
    def pieces(text):
        latin = set(re.findall(r"[a-z0-9_]+", text.lower()))
        cjk = {text[i : i + 2] for i in range(len(text) - 1) if "一" <= text[i] <= "鿿" and "一" <= text[i + 1] <= "鿿"}
        return latin | cjk

    left, right = pieces(a), pieces(b)
    return len(left & right) / len(left | right) if left and right else 0.0


def one_line(value, what, errors, required=True):
    if not isinstance(value, str) or not value.strip():
        if required or value not in ("", None):
            errors.append("%s must not be empty" % what)
        return ""
    if "\n" in value.strip():
        errors.append("%s must be one line" % what)
    return value.strip()


def examine(plan, memories, removals, cwd, applied=None):
    """Validate the selected part of the plan; raise if its basis is unreadable.

    ``applied`` names what an earlier ``apply`` of this plan already wrote or
    deleted; those items are reported as done and are left alone.
    """
    errors, warnings = [], []
    written_before = set((applied or {}).get("written", []))
    deleted_before = set((applied or {}).get("deleted", []))
    done = {"written": [], "deleted": []}
    # Numbers are those of the full preview, also when only part is selected.
    place = {id(m): i for i, m in enumerate(plan.get("memories") or [], 1)}
    place.update({id(d): i for i, d in enumerate(plan.get("deletions") or [], 1)})
    memory_dir = plan.get("memory_dir")
    if not isinstance(memory_dir, str) or not os.path.isabs(memory_dir):
        raise PlanError("memory_dir in the plan must be an absolute path")
    folder = os.path.dirname(os.path.realpath(memory_dir))
    project_dir = os.path.basename(folder)
    if os.path.dirname(folder) != projects_root() or os.path.basename(os.path.realpath(memory_dir)) != "memory" or not project_dir:
        errors.append("memory_dir must be ~/.claude/projects/<project directory>/memory, but it is %s" % memory_dir)
    words, session_projects = words_of_sources(plan)
    if not errors:
        # A session belongs to the project whose directory its file is in. A
        # file from anywhere else belongs to the project the user is in now.
        belongs = sorted({p for p in session_projects.values() if p})
        if belongs and belongs != [project_dir]:
            errors.append("these sessions belong to project %s; the memories belong in %s, not %s" % (", ".join(belongs), memory_dir_for(belongs[0]), memory_dir))
        if not belongs and project_dir != extract.project_dir_for_path(cwd):
            current = extract.project_dir_for_path(cwd)
            errors.append("the session files are not under ~/.claude/projects; the memories belong in %s of the current project (%s), not %s" % (memory_dir_for(current), current, memory_dir))

    existing = memory_files(memory_dir)
    planned = [m.get("file") for m in memories if isinstance(m, dict)]
    gone = [d.get("file") for d in removals if isinstance(d, dict)]
    known = (set(existing) - set(gone)) | set(planned)
    texts, descriptions = {}, []
    for item in memories:
        number = place.get(id(item))
        what = "memory [%s]" % number
        if not isinstance(item, dict):
            errors.append("%s: wrong format" % what)
            continue
        file_name, action = item.get("file"), item.get("action")
        if not isinstance(file_name, str) or not file_name.endswith(".md") or not NAME.match(file_name[:-3]) or file_name == "MEMORY.md":
            errors.append("%s: the file name must look like some-name.md, using only lowercase letters, digits and hyphens" % what)
            continue
        if file_name in written_before:
            done["written"].append(file_name)
            continue
        if planned.count(file_name) > 1:
            errors.append("%s: %s appears more than once in the plan" % (what, file_name))
        if file_name in gone:
            errors.append("%s: %s is also in the deletions" % (what, file_name))
        if action not in ("create", "update"):
            errors.append("%s: action must be create or update" % what)
        elif action == "create" and file_name in existing:
            errors.append("%s: %s already exists; use update to change it" % (what, file_name))
        elif action == "update" and file_name not in existing:
            errors.append("%s: %s does not exist; cannot update" % (what, file_name))
        kind = item.get("type")
        if kind not in TYPES:
            errors.append("%s: type must be one of %s" % (what, "/".join(TYPES)))
        one_line(item.get("title"), "the title of %s" % what, errors)
        one_line(item.get("hook"), "the hook of %s" % what, errors)
        description = one_line(item.get("description"), "the description of %s" % what, errors)
        if len(description) > 300:
            errors.append("%s: description is too long, over 300 characters" % what)
        body = item.get("body")
        if not isinstance(body, str) or not body.strip():
            errors.append("%s: the body must not be empty" % what)
            body = ""
        elif len(body) > 1500:
            warnings.append("%s: the body is over 1500 characters; memories should be short" % what)
        if kind in NEEDS_WHY and body.strip():
            if not WHY.search(body):
                errors.append("%s: a memory of this type needs a **Why:** line in its body" % what)
            if not HOW.search(body):
                errors.append("%s: a memory of this type needs a **How to apply:** line in its body" % what)
        for link in LINK.findall(body + " " + description):
            if "%s.md" % link.strip() not in known:
                errors.append("%s: [[%s]] has no matching memory file, neither existing nor to be written" % (what, link.strip()))
        for label in secrets_in(json.dumps({k: item.get(k) for k in ("title", "hook", "description", "body")}, ensure_ascii=False)):
            errors.append("%s: looks like it contains a credential (%s). Credentials never go into memories" % (what, label))
        if SUSPICIOUS.search(body + " " + description):
            warnings.append("%s: the body has a long run of characters that looks random; make sure it is not a credential" % what)
        if RELATIVE_DATE.search(body):
            warnings.append("%s: the body uses a relative date (today, last week, recently, ...); use a concrete date" % what)
        if action == "update" and not squash(str(item.get("change", ""))):
            errors.append("%s: an update needs change to say what changed and why" % what)
        check_evidence(item, what, words, errors)
        if description:
            for other_number, other in descriptions:
                if overlap(description, other) > 0.8:
                    errors.append("%s: the description is almost the same as memory [%d]; merge them" % (what, other_number))
            descriptions.append((number, description))
            texts[file_name] = (description + "\n" + body, number)
    # A new memory that repeats an existing one it does not update.
    for file_name, (text, number) in texts.items():
        for other in existing:
            if other in planned or other in gone:
                continue
            with open(os.path.join(memory_dir, other), "r", encoding="utf-8") as handle:
                if overlap(text, handle.read()) > 0.5:
                    warnings.append("memory [%d] looks a lot like the existing %s: make sure they are not the same; if they are, use update" % (number, other))
    for item in removals:
        number = place.get(id(item))
        what = "deletion [D%s]" % number
        if not isinstance(item, dict):
            errors.append("%s: wrong format" % what)
            continue
        file_name = item.get("file")
        if isinstance(file_name, str) and file_name in deleted_before:
            done["deleted"].append(file_name)
            continue
        if not isinstance(file_name, str) or file_name not in existing:
            errors.append("%s: %s is not a file in this memory directory" % (what, file_name))
            continue
        if file_name in planned:
            errors.append("%s: %s is also in the memories to write" % (what, file_name))
        if not squash(str(item.get("reason", ""))):
            errors.append("%s: give a reason saying why it is deleted" % what)
        check_evidence(item, what, words, errors)
    for number, item in enumerate(plan.get("unsure") or [], 1):
        if isinstance(item, dict) and item.get("evidence"):
            check_evidence(item, "unsure [U%d]" % number, words, errors)
    return errors, warnings, words, existing, done


# ---------------------------------------------------------------- the preview


def short(time):
    return str(time or "")[:16].replace("T", " ")


def redact(text):
    """Credentials never reach a reply; a match is replaced by a marker."""
    for _, pattern in SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text


LIST_LIMIT = 40


def recognised(words, sources):
    """The user's messages the extractor made out, listed for the user to check.

    This is where a wrong extraction shows: a notification or a paste that was
    taken for the user's words would be listed here.
    """
    order = [s.get("session_id") for s in sources if isinstance(s, dict)]
    total = sum(len(words.get(key) or []) for key in order)
    if total > LIST_LIMIT:
        return ["%d user messages were recognized, more than %d, so they are not listed one by one here." % (total, LIST_LIMIT), ""]
    lines = []
    for session_id in order:
        entries = words.get(session_id) or []
        if not entries:
            continue
        lines.append("Recognized user messages · %s (%d entries; only these count as the user's own words)" % (str(session_id)[:8], len(entries)))
        for number, entry in enumerate(entries, 1):
            marks = []
            if entry.get("repeat"):
                marks.append("duplicates: %d" % (entry["repeat"]))
            if entry.get("source") == "queue":
                marks.append("typed mid-turn")
            tail_note = " (%s)" % ", ".join(marks) if marks else ""
            lines.append("  %d. %s  %s  %s%s" % (number, short(entry.get("ts"))[5:], entry["kind"], redact(squash(entry["text"])[:20]), tail_note))
    return lines + [""]


def shown(piece):
    """``time, session: quote`` of one piece of evidence, leaving out what is missing."""
    parts = [p for p in (short(piece.get("time")), str(piece.get("session") or "")[:8]) if p]
    quote = squash(str(piece.get("quote", "")))[:120]
    return ", ".join(parts) + (": " if parts else "") + quote


def preview(plan, memories, removals, words, warnings, done=None):
    lines = ["Target memory directory: %s" % plan.get("memory_dir"), ""]
    sources = [s for s in plan.get("sources") or [] if isinstance(s, dict)]
    if sources:
        lines.append("Source sessions:")
        for source in sources:
            entries = words.get(source.get("session_id")) or []
            times = sorted(e["ts"] for e in entries if e["ts"])
            span = ", %d entries of the user's own, %s to %s" % (len(entries), short(times[0]), short(times[-1])) if times else ""
            lines.append("  - %s%s" % (source.get("session_id") or source.get("file"), span))
        lines.append("")
        lines += recognised(words, sources)
    unsure = plan.get("unsure") or []
    done = done or {"written": [], "deleted": []}
    # The numbers are those of the full preview, so that the user can point at
    # an item by the number they were shown.
    place = {id(m): i for i, m in enumerate(plan.get("memories") or [], 1)}
    place.update({id(d): i for i, d in enumerate(plan.get("deletions") or [], 1)})
    todo = [m for m in memories if isinstance(m, dict) and m.get("file") not in done["written"]]
    to_remove = [d for d in removals if isinstance(d, dict) and d.get("file") not in done["deleted"]]
    if not memories and not removals and not unsure:
        lines.append("Nothing was found worth remembering long-term; nothing will be written.")
        return "\n".join(lines)
    created = [(place[id(m)], m) for m in todo if m.get("action") == "create"]
    updated = [(place[id(m)], m) for m in todo if m.get("action") == "update"]
    # Whatever comes first in the plan is shown first.
    groups = [("Memories to update", updated), ("Memories to create", created)]
    if updated and created and created[0][0] < updated[0][0]:
        groups.reverse()
    for heading, group in groups:
        if group:
            lines.append("%s (%d)" % (heading, len(group)))
            for number, item in group:
                lines.append("  [%d] %s · %s" % (number, item.get("type"), item.get("file")))
                lines.append("      Title: %s" % item.get("title"))
                lines.append("      Description: %s" % item.get("description"))
                if item.get("action") == "update":
                    lines.append("      Change: %s" % item.get("change"))
                for piece in item.get("evidence") or []:
                    if isinstance(piece, dict):
                        lines.append("      Evidence (%s)" % shown(piece))
            lines.append("")
    if done["written"]:
        lines.append("Written last time, skipped now (%d): %s" % (len(done["written"]), ", ".join(done["written"])))
        lines.append("")
    if done["deleted"]:
        lines.append("Deleted last time, skipped now (%d): %s" % (len(done["deleted"]), ", ".join(done["deleted"])))
        lines.append("")
    if to_remove:
        lines.append("Memories proposed for deletion (%d)" % len(to_remove))
        for item in to_remove:
            lines.append("  [D%d] %s" % (place[id(item)], item.get("file")))
            lines.append("      Reason: %s" % item.get("reason"))
            for piece in item.get("evidence") or []:
                if isinstance(piece, dict):
                    lines.append("      Evidence (%s)" % shown(piece))
        lines.append("")
    if unsure:
        lines.append("Unsure (%d, not written by default)" % len(unsure))
        for number, item in enumerate(unsure, 1):
            if isinstance(item, dict):
                lines.append("  [U%d] %s" % (number, item.get("note")))
        lines.append("")
    if warnings:
        lines.append("Worth a look:")
        lines += ["  - %s" % warning for warning in warnings]
        lines.append("")
    if not todo and not to_remove:
        lines.append("Every item in this selection was already written or deleted last time; there is nothing to write now.")
    else:
        lines.append("This is only a preview; nothing has been written. To write, confirm with /%s --write; to write only some, use /%s --write 1 3; to delete, use --delete D1. What is not named is not written." % (SKILL_NAME, SKILL_NAME))
    return "\n".join(lines)


# ---------------------------------------------------------------- writing


def write_atomic(path, data, mode):
    """Write a file whole: to a temporary name first, then into place."""
    descriptor, temporary = tempfile.mkstemp(prefix=".%s." % os.path.basename(path), dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def now():
    """The moment, in the form the harness writes its ``modified`` field in."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def mode_of(path, default):
    return os.stat(path).st_mode & 0o777 if os.path.exists(path) else default


def applied_file(plan_path):
    return os.path.join(os.path.dirname(os.path.abspath(plan_path)), "applied.json")


def read_applied(plan_path):
    """What an earlier apply of this plan wrote or deleted; kept next to the plan."""
    try:
        with open(applied_file(plan_path), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def apply(plan, memories, removals, cwd, plan_path):
    """Write the selected part of the plan — everything, or nothing."""
    applied = read_applied(plan_path)
    errors, warnings, _, _, done = examine(plan, memories, removals, cwd, applied)
    if errors:
        raise PlanError("; ".join(errors))
    memories = [item for item in memories if isinstance(item, dict) and item["file"] not in done["written"]]
    removals = [item for item in removals if isinstance(item, dict) and item["file"] not in done["deleted"]]
    memory_dir = plan["memory_dir"]
    index_path = os.path.join(memory_dir, "MEMORY.md")
    index_before = open(index_path, "rb").read() if os.path.exists(index_path) else None
    # Everything is prepared before the first write.
    writes = []
    for item in memories:
        path = os.path.join(memory_dir, item["file"])
        extra = {}
        if item["action"] == "update":  # keep what the harness added to the file's metadata
            with open(path, "r", encoding="utf-8") as handle:
                data, _ = parse_memory(handle.read())
            extra = data.get("metadata") if isinstance(data, dict) and isinstance(data.get("metadata"), dict) else {}
            if "modified" in extra:  # the harness stamps its own files with the time of the last change
                extra = dict(extra, modified=now())
        text = render_memory(item["file"][:-3], item["description"], item["type"], item["body"], extra)
        writes.append((path, text.encode("utf-8"), mode_of(path, 0o600)))
    # In the index, the line of an updated memory takes the place of the old
    # one, a new memory goes to the end, and a deleted one's line goes away.
    # Every other line stays exactly as it was.
    new_line = {}
    for item in memories:
        hook = item["hook"].strip()
        new_line[item["file"]] = "- [%s](%s)%s" % (item["title"], item["file"], " — %s" % hook if hook else "")
    removed = {item["file"] for item in removals}
    kept, seen = [], set()
    for line in (index_before or b"").decode("utf-8").splitlines():
        target = next((f for f in list(new_line) + sorted(removed) if points_to(line, f)), None)
        if target is None:
            kept.append(line)
        elif target in new_line and target not in seen:
            kept.append(new_line[target])
            seen.add(target)
    lines = kept + [new_line[f] for f in new_line if f not in seen]
    index_after = ("\n".join(lines) + "\n").encode("utf-8")
    removal_paths = [os.path.join(memory_dir, item["file"]) for item in removals]

    os.makedirs(memory_dir, mode=0o700, exist_ok=True)
    before = {path: (open(path, "rb").read(), mode_of(path, 0o600)) if os.path.exists(path) else (None, None) for path in [w[0] for w in writes] + removal_paths + [index_path]}
    changed = []
    try:
        for path, data, mode in writes:
            write_atomic(path, data, mode)
            changed.append(path)
        for path in removal_paths:
            os.remove(path)
            changed.append(path)
        write_atomic(index_path, index_after, mode_of(index_path, 0o644))
        changed.append(index_path)
    except BaseException as error:
        if not changed:
            raise PlanError("cannot write; nothing was changed: %s" % error)
        for path in changed:  # put back what was changed, newest first
            data, mode = before[path]
            try:
                if data is None:
                    os.unlink(path)
                else:
                    write_atomic(path, data, mode)
            except OSError:
                pass
        raise PlanError("failed part-way; everything was rolled back: %s" % error)
    written = sorted(set(applied.get("written", [])) | {item["file"] for item in memories})
    deleted = sorted(set(applied.get("deleted", [])) | {item["file"] for item in removals})
    if memories or removals:
        with open(applied_file(plan_path), "w", encoding="utf-8") as handle:
            json.dump({"written": written, "deleted": deleted}, handle, ensure_ascii=False, indent=1)
    return {
        "created": [item["file"] for item in memories if item["action"] == "create"],
        "updated": [item["file"] for item in memories if item["action"] == "update"],
        "deleted": [item["file"] for item in removals],
        "skipped": done,
        "memory_dir": memory_dir,
        "problems_after": directory_problems(memory_dir),
        "warnings": warnings,
    }


# ---------------------------------------------------------------- commands


def command_check(args):
    plan = load_plan(args.plan)
    memories, removals = select(plan, args.only, args.deletions)
    applied = read_applied(args.plan)
    errors, warnings, words, _, done = examine(plan, memories, removals, args.cwd or os.getcwd(), applied)
    text = preview(plan, memories, removals, words, warnings, done)
    if args.json:
        print(json.dumps({"ok": not errors, "errors": errors, "warnings": warnings, "token": token_of(plan.get("memory_dir"), memories, removals), "preview": text, "applied_before": done}, ensure_ascii=False, indent=1))
    else:
        print(text)
        if errors:
            print("\nThe check did not pass:")
            print("\n".join("  - %s" % error for error in errors))
    return 0 if not errors else 2


def command_apply(args):
    plan = load_plan(args.plan)
    memories, removals = select(plan, args.only, args.deletions)
    if args.confirm != token_of(plan.get("memory_dir"), memories, removals):
        print(json.dumps({"error": "wrong confirmation token. Run check on the same selection first to get the preview and the token, and apply only after the user confirms."}, ensure_ascii=False))
        return 2
    try:
        result = apply(plan, memories, removals, args.cwd or os.getcwd(), args.plan)
    except PlanError as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False, indent=1))
        return 2
    except OSError as error:
        print(json.dumps({"error": "cannot write; nothing was changed: %s" % error}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if not result["problems_after"] else 1


def command_verify(args):
    if not os.path.isdir(args.memory_dir):
        print(json.dumps({"error": "the memory directory does not exist: %s" % args.memory_dir}, ensure_ascii=False))
        return 2
    problems = directory_problems(args.memory_dir)
    print(json.dumps({"memory_dir": args.memory_dir, "ok": not problems, "memories": len(memory_files(args.memory_dir)), "problems": problems}, ensure_ascii=False, indent=1))
    return 0 if not problems else 1


def command_snapshot(args):
    if not os.path.isdir(args.memory_dir):
        print("(the memory directory does not exist: %s)" % args.memory_dir)
        return 0
    for file_name in sorted(os.listdir(args.memory_dir)):
        path = os.path.join(args.memory_dir, file_name)
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                print("%s  %s" % (hashlib.sha256(handle.read()).hexdigest(), file_name))
    return 0


def command_where(args):
    project_dir = extract.project_dir_for_path(args.cwd or os.getcwd())
    print(json.dumps({"project_dir": project_dir, "memory_dir": memory_dir_for(project_dir)}, ensure_ascii=False))
    return 0


def command_clean(args):
    """Remove the working directory of a run. Only the one this skill made."""
    target = os.path.realpath(args.dir)
    temporary = os.path.realpath(tempfile.gettempdir())
    if os.path.dirname(target) != temporary or not os.path.basename(target).startswith("session-to-memory-") or os.path.islink(args.dir):
        print(json.dumps({"error": "not a working directory this skill made; not removing it: %s" % args.dir}, ensure_ascii=False))
        return 2
    if os.path.isdir(target):
        shutil.rmtree(target)
    print(json.dumps({"removed": target}, ensure_ascii=False))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check, preview and apply memories against a memory directory.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "apply"):
        sub = commands.add_parser(name)
        sub.add_argument("--plan", required=True)
        sub.add_argument("--only", help="the numbers of the memories to act on, e.g. 1,3")
        sub.add_argument("--deletions", help="the numbers of the deletions to act on, e.g. D1,D2")
        sub.add_argument("--cwd", help="treat this directory as the current project (for tests)")
        if name == "check":
            sub.add_argument("--json", action="store_true", help="machine-readable output, with the token")
        else:
            sub.add_argument("--confirm", required=True, help="the token check printed for the same selection")
    verifier = commands.add_parser("verify")
    verifier.add_argument("--memory-dir", required=True)
    snapshotter = commands.add_parser("snapshot")
    snapshotter.add_argument("--memory-dir", required=True)
    commands.add_parser("where").add_argument("--cwd")
    commands.add_parser("clean").add_argument("--dir", required=True)
    args = parser.parse_args(argv)
    for name in ("plan", "memory_dir", "dir", "cwd"):
        if getattr(args, name, None) is not None:  # a quoted ~ is not expanded by the shell
            setattr(args, name, os.path.expanduser(getattr(args, name)))
    try:
        return {"check": command_check, "apply": command_apply, "verify": command_verify, "snapshot": command_snapshot, "where": command_where, "clean": command_clean}[
            args.command
        ](args)
    except PlanError as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False, indent=1))
        return 2


if __name__ == "__main__":
    sys.exit(main())
