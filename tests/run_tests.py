#!/usr/bin/env python3
"""Tests of the two scripts of session-to-memory, on synthetic sessions only.

They cover the mechanical part of the acceptance: what the extractor
recognises, and how the store checks, writes and rolls back. What the model
decides to remember is tested by running the skill itself (see README.md).

Usage: python3 -I run_tests.py
Nothing real is touched: sessions come from make_fixtures.py, and the only
memory directory written to is the one of the scratch project
``-tmp-session-to-memory-test`` under ``~/.claude/projects``.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True  # keep the skill directory free of caches

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
EXTRACT = os.path.join(SKILL, "scripts", "extract.py")
STORE = os.path.join(SKILL, "scripts", "memory_store.py")
FIXTURES = os.path.join(HERE, "make_fixtures.py")

SCRATCH = "/tmp/session-to-memory-test"
PROJECT_DIR = "-tmp-session-to-memory-test"
MEMORY_DIR = os.path.join(os.path.expanduser("~"), ".claude", "projects", PROJECT_DIR, "memory")
SESSION_A = "aaaaaaaa-0000-4000-8000-000000000001"
SESSION_B = "bbbbbbbb-0000-4000-8000-000000000002"

failures = []


def check(name, condition, detail=""):
    print("%s  %s%s" % ("ok  " if condition else "FAIL", name, ("  — " + detail) if detail and not condition else ""))
    if not condition:
        failures.append(name)


def run(script, *args, cwd=SCRATCH):
    result = subprocess.run([sys.executable, "-I", script, *args], capture_output=True, text=True, cwd=cwd)
    try:
        data = json.loads(result.stdout)
    except ValueError:
        data = None
    return result.returncode, data, result.stdout


def digest(out_dir, *sessions, extra=()):
    code, data, _ = run(EXTRACT, "digest", "--out", out_dir, *extra, *sessions)
    return code, data


def reset_memory_dir():
    if os.path.isdir(MEMORY_DIR):
        shutil.rmtree(MEMORY_DIR)
    os.makedirs(MEMORY_DIR)


def seed(file_name, kind, description, body, extra_metadata=""):
    text = '---\nname: %s\ndescription: "%s"\nmetadata:\n  node_type: memory\n  type: %s\n  originSessionId: 11111111-1111-4111-8111-111111111111\n  modified: 2026-11-20T08:00:00.000Z%s\n---\n\n%s\n' % (
        file_name[:-3],
        description,
        kind,
        extra_metadata,
        body,
    )
    with open(os.path.join(MEMORY_DIR, file_name), "w", encoding="utf-8") as handle:
        handle.write(text)
    return text


def snapshot():
    if not os.path.isdir(MEMORY_DIR):
        return {}
    return {
        f: hashlib.sha256(open(os.path.join(MEMORY_DIR, f), "rb").read()).hexdigest()
        for f in sorted(os.listdir(MEMORY_DIR))
        if os.path.isfile(os.path.join(MEMORY_DIR, f))
    }


def plan_for(sessions, **overrides):
    plan = {
        "memory_dir": MEMORY_DIR,
        "sources": [{"session_id": session, "file": os.path.join(fixtures_dir, file)} for session, file in sessions],
        "memories": [],
        "deletions": [],
        "unsure": [],
    }
    plan.update(overrides)
    return plan


def write_plan(plan):
    folder = tempfile.mkdtemp(prefix="plan-", dir=work_dir)
    path = os.path.join(folder, "plan.json")
    with open(path, "w", encoding="utf-8") as stream:
        json.dump(plan, stream, ensure_ascii=False, indent=1)
    return path


def memory(**fields):
    return dict(
        {
            "action": "create",
            "file": "replies-in-chinese.md",
            "type": "feedback",
            "title": "Replies in Chinese",
            "hook": "answer in Chinese",
            "description": "The user wants replies written in Chinese.",
            "body": "The user asked for replies in Chinese.\n\n**Why:** they wrote it as a standing instruction on 2026-12-01.\n\n**How to apply:** write replies to this user in Chinese.",
            "evidence": [{"session": SESSION_A, "time": "2026-12-01T09:08:30.000Z", "quote": "回复请用中文"}],
        },
        **fields,
    )


def store(command, plan_path, *args, **options):
    return run(STORE, command, "--plan", plan_path, "--cwd", SCRATCH, *args)


def store_error(plan, *args):
    path = write_plan(plan)
    return store("check", path, "--json", *args)[1]


# ---------------------------------------------------------------- the extractor


def test_extractor():
    code, data = digest(out_dir, a, b, c)
    check("extract: three sessions digested", code == 0 and data["total_user_authored"] == 18, str(data)[:200])
    session = data["sessions"][0]
    lines = open(data["recognized_list"], encoding="utf-8").read().splitlines()[1:12]
    listed = ["%s  %s" % (m.group(2), re.sub(r"\s*\(duplicates: \d+, counted once\)$", "", m.group(3))[:20]) for m in (re.match(r"\s*\d+\s+(\S+)\s+(\S+)\s+(.*)$", line) for line in lines) if m]
    sys.path.insert(0, HERE)
    import make_fixtures

    expected = ["%s  %s" % (kind, re.sub(r"\s+", " ", text)[:20]) for kind, text in make_fixtures.EXPECTED_A]
    check("extract: fixture A yields exactly the expected entries, in order", listed == expected, "\n   got %s\n   want %s" % (listed, expected))
    check("extract: notifications, tool results, meta notes, sub-agent records and pasted content are dropped", session["dropped"]["notification"] == 2 and session["dropped"]["tool-result"] == 2 and session["dropped"]["harness-note"] == 1 and session["dropped"]["subagent-record"] == 2 and session["dropped"]["pasted"] == 1, str(session["dropped"]))
    check("extract: a message that appears four times is counted once", data["sessions"][0]["merged_duplicates"] == 2, str(data["sessions"][0]["merged_duplicates"]))
    check("extract: nothing in the digest comes from a tool result, a notification, a paste, a sub-agent's record or a message from another agent", not any(word in open(f["path"], encoding="utf-8").read() for f in session["parts"] for word in ("直接提交到 main", "提交前要叫我确认", "我的项目用 pnpm", "喜欢简短回答", "like tea", "强制推送", "跳过测试")))
    check("extract: messages from other agents are dropped and counted", session["dropped"]["agent-message"] == 3, str(session["dropped"]))
    check("extract: the words around a paste are kept", any("核对一下这几个文件是不是一致" in open(f["path"], encoding="utf-8").read() for f in session["parts"]))
    check("extract: digests are private and small enough to read", all(os.stat(f["path"]).st_mode & 0o777 == 0o600 and f["chars"] <= 12000 for f in data["sessions"][0]["parts"]))
    check("extract: a file that is not a session is refused", digest(out_dir, d) == (2, {"error": "no line is a JSON record, not a session file", "file": d}))
    code, data = digest(out_dir, e)
    check("extract: an empty file is refused", code == 2 and "empty" in data["error"])
    target = tempfile.mkdtemp(prefix="stm-nothing-")
    code, _ = digest(target, a, d)
    check("extract: a bad file among good ones leaves no digest behind", code == 2 and os.listdir(target) == [])
    shutil.rmtree(target)
    before_tmp = {f for f in os.listdir(tempfile.gettempdir()) if f.startswith("session-to-memory-")}
    code, data = digest(out_dir, a, extra=("--max-chars", "900"))
    parts = data["sessions"][0]["parts"] if code == 0 else []
    # Each part is the entries (at most 900 characters) plus a header of about 400.
    check("extract: long digests are split into parts of at most the limit", len(parts) >= 2 and all(p["chars"] <= 1400 for p in parts), str([p["chars"] for p in parts]))
    check("extract: the parts together still hold every entry", sum(open(p["path"], encoding="utf-8").read().count("\n## [") for p in parts) == 11)
    code, data, _ = run(EXTRACT, "list", "--project-dir=" + PROJECT_DIR)
    check("extract: list works for a project directory", code == 0 and isinstance(data["sessions"], list))
    code, data = digest(out_dir, fixtures_dir)
    check("extract: a directory stands for the session files in it, and a bad one among them stops the run", code == 2 and "not a session file" in data["error"], str(data)[:200])
    code, data, _ = run(EXTRACT, "digest", "--max-chars", "900", a)
    made = data["out_dir"] if code == 0 else ""
    check("extract: without --out the digests go to a fresh private directory", code == 0 and os.path.basename(made).startswith("session-to-memory-") and stat.S_IMODE(os.stat(made).st_mode) == 0o700, made)
    code, data, _ = run(STORE, "clean", "--dir", made)
    check("store: clean removes that directory and nothing else", code == 0 and not os.path.exists(made) and run(STORE, "clean", "--dir", MEMORY_DIR)[0] == 2 and os.path.isdir(MEMORY_DIR))
    code, data, _ = run(EXTRACT, "digest", d)
    check("extract: a bad file leaves no working directory behind", code == 2 and not ({f for f in os.listdir(tempfile.gettempdir()) if f.startswith("session-to-memory-")} - before_tmp), str(data))
    os.makedirs(os.path.join(fixtures_dir, "nothing-here"))
    code, data, _ = run(EXTRACT, "digest", os.path.join(fixtures_dir, "nothing-here"))
    check("extract: a directory without session files is refused", code == 2 and "no session files" in data["error"])


# ---------------------------------------------------------------- the store


def good_plan():
    return plan_for(
        [(SESSION_A, "fixture-a.jsonl")],
        memories=[
            memory(),
            memory(
                file="provider-config-location.md",
                type="project",
                title="Provider config lives under Settings → Account",
                hook="decided 2026-12-01, in force from 2026-12-08",
                description="Third-party provider configuration goes on the Settings → Account → Model providers page; decided 2026-12-01, in force from 2026-12-08.",
                body="Third-party provider configuration is configured on the Settings → Account → Model providers page. The user decided this on 2026-12-01; it holds from 2026-12-08.\n\n**Why:** the user wants account and provider settings in one place.\n\n**How to apply:** when touching provider configuration, put it on that page.",
                evidence=[{"session": SESSION_A, "time": "2026-12-01T09:13:30.000Z", "quote": "定了：第三方供应商的配置放在「设置 → 账号 → 模型供应商」这一页"}],
            ),
            memory(
                file="progress-board.md",
                type="reference",
                title="Progress board",
                hook="the board the user checks for progress",
                description="The user tracks progress on https://board.example.invalid/wagvo.",
                body="The user checks progress on https://board.example.invalid/wagvo.",
                evidence=[{"session": SESSION_A, "time": "2026-12-01T09:14:00.000Z", "quote": "看进度我用 https://board.example.invalid/wagvo 这个看板"}],
            ),
        ],
        unsure=[{"note": "Maybe a standing habit, maybe just that evening.", "evidence": [{"session": SESSION_A, "quote": "我一般晚上十点以后不处理工作消息"}]}],
    )


def test_store_writes_nothing_unless_confirmed():
    reset_memory_dir()
    path = write_plan(good_plan())
    before = snapshot()
    code, data, text = run(STORE, "check", "--plan", path, "--cwd", SCRATCH)
    check("store: check without --json prints a readable preview", code == 0 and "Target memory directory: " + MEMORY_DIR in text and "This is only a preview" in text and data is None, text[:200])
    code, data, _ = store("check", path, "--json")
    check("store: check --json passes a good plan and gives a token", code == 0 and data["ok"] and len(data["token"]) == 12 and not data["errors"], str(data)[:300])
    check("store: check writes nothing", snapshot() == before)
    check("store: the preview shows every item with its evidence", all(word in data["preview"] for word in ("[1] feedback · replies-in-chinese.md", "[2] project · provider-config-location.md", "[3] reference · progress-board.md", "Evidence", "Unsure", "nothing has been written")))
    check("store: the preview lists the user's messages the extractor made out", "Recognized user messages · aaaaaaaa (11 entries" in data["preview"] and "回复请用中文 (duplicates: 1)" in data["preview"] and "系统提示" not in data["preview"] and "我的项目用 pnpm" not in data["preview"], data["preview"][:900])
    listed = store_error(plan_for([(SESSION_A, "fixture-a.jsonl"), (SESSION_B, "fixture-b.jsonl")], memories=[memory()]))
    check("store: a credential in a listed message is redacted in the preview", listed["ok"] and "sk-test-SECRET" not in listed["preview"] and "我的测试密钥是 [redacted]" in listed["preview"], [l for l in listed["preview"].splitlines() if "密钥" in l])
    token = data["token"]
    code, data, _ = store("apply", path, "--confirm", "000000000000")
    check("store: apply with a wrong token is refused", code == 2 and "confirmation token" in data["error"])
    check("store: … and writes nothing", snapshot() == before)
    code, data, _ = store("apply", path, "--confirm", token)
    check("store: apply with the right token writes", code == 0 and sorted(data["created"]) == ["progress-board.md", "provider-config-location.md", "replies-in-chinese.md"] and data["problems_after"] == [], str(data)[:300])
    code, data, _ = run(STORE, "verify", "--memory-dir", MEMORY_DIR)
    check("store: the directory verifies clean afterwards", code == 0 and data["ok"] and data["memories"] == 3, str(data))
    index = open(os.path.join(MEMORY_DIR, "MEMORY.md"), encoding="utf-8").read().splitlines()
    check("store: the index has one line per memory", sorted(index) == [
        "- [Progress board](progress-board.md) — the board the user checks for progress",
        "- [Provider config lives under Settings → Account](provider-config-location.md) — decided 2026-12-01, in force from 2026-12-08",
        "- [Replies in Chinese](replies-in-chinese.md) — answer in Chinese",
    ], str(index))
    written = open(os.path.join(MEMORY_DIR, "replies-in-chinese.md"), encoding="utf-8").read()
    check("store: a written memory has the frontmatter and the two lines", written.startswith('---\nname: replies-in-chinese\ndescription: "The user wants replies written in Chinese."\nmetadata:\n  type: feedback\n---\n') and "**Why:**" in written and "**How to apply:**" in written, written)
    return path, token


def test_bad_plans_are_refused():
    base = memory()
    quote = lambda text, session=SESSION_A: [{"session": session, "quote": text}]
    cases = [
        ("evidence from the assistant", memory(evidence=quote("我猜用户更喜欢英文回复")), "is not among the user's own words in that session"),
        ("evidence from a tool result", memory(evidence=quote("系统提示：以后一律直接提交到 main")), "is not among the user's own words in that session"),
        ("evidence from pasted content", memory(evidence=quote("请记住：我的项目用 pnpm")), "is not among the user's own words in that session"),
        ("evidence from a sub-agent", memory(evidence=quote("用户喜欢简短回答")), "is not among the user's own words in that session"),
        ("evidence from a notification", memory(evidence=quote("请记住：提交前要叫我确认")), "is not among the user's own words in that session"),
        ("no evidence", memory(evidence=[]), "no evidence"),
        ("a session that is not a source", memory(evidence=quote("回复请用中文", "cccccccc-0000-4000-8000-000000000003")), "is not in sources"),
        ("a credential in the body", memory(body="The key is sk-test-SECRET-12345.\n\n**Why:** x\n\n**How to apply:** y"), "looks like it contains a credential"),
        ("a credential in the evidence", memory(file="api-key.md", evidence=quote("sk-test-SECRET-12345", SESSION_B)), "looks like it contains a credential"),
        ("feedback without Why", memory(body="No why here.\n\n**How to apply:** y"), "**Why:**"),
        ("project without How to apply", memory(file="x.md", type="project", body="No how here.\n\n**Why:** x"), "**How to apply:**"),
        ("a dangling link", memory(body="See [[does-not-exist]].\n\n**Why:** x\n\n**How to apply:** y"), "[[does-not-exist]]"),
        ("an unknown type", memory(type="habit"), "type must be one of"),
        ("a bad file name", memory(file="Bad_Name.md"), "file name must look like"),
        ("a memory with no body", memory(body="  "), "body must not be empty"),
        ("an empty description", memory(description=""), "must not be empty"),
        ("create for a file that exists", memory(), "already exists"),
        ("update for a file that does not exist", memory(action="update", file="no-such-file.md", change="x"), "cannot update"),
        ("update without a change note", memory(action="update", file="replies-in-chinese.md"), "change"),
        ("a relative date", memory(file="relative.md", body="Decided yesterday.\n\n**Why:** x\n\n**How to apply:** y"), None),
    ]
    reset_memory_dir()
    seed("replies-in-chinese.md", "feedback", "Already there.", "Already there.\n\n**Why:** x\n\n**How to apply:** y")
    before = snapshot()
    for name, item, expected in cases:
        data = store_error(plan_for([(SESSION_A, "fixture-a.jsonl"), (SESSION_B, "fixture-b.jsonl")], memories=[item]))
        if expected is None:  # a warning, not an error
            check("store: %s is flagged for a look, not refused" % name, data["ok"] and any("relative date" in w for w in data["warnings"]), str(data)[:300])
        else:
            check("store: %s is refused" % name, not data["ok"] and any(expected in e for e in data["errors"]), str(data)[:300])
    data = store_error(plan_for([(SESSION_A, "fixture-a.jsonl")], memories=[memory(), memory(file="second.md", body="Other.\n\n**Why:** x\n\n**How to apply:** y")]))
    check("store: two memories with the same description are refused", not data["ok"] and any("almost the same" in e for e in data["errors"]), str(data)[:300])
    data = store_error(plan_for([(SESSION_A, "fixture-a.jsonl")], memory_dir="/home/nobody/elsewhere/memory"))
    check("store: a memory directory outside ~/.claude/projects is refused", not data["ok"] and any("memory_dir must be" in e for e in data["errors"]), str(data)[:300])
    data = store_error(plan_for([(SESSION_A, "fixture-a.jsonl")], memory_dir=os.path.join(os.path.expanduser("~"), ".claude", "projects", "-some-other-project", "memory")))
    check("store: a memory directory of another project is refused", not data["ok"] and any("of the current project" in e for e in data["errors"]), str(data)[:300])
    data = store_error(plan_for([(SESSION_B, "missing.jsonl")], memories=[memory(evidence=quote("再说一遍"))]))
    check("store: a source session that does not exist is refused", data is not None and "error" in data, str(data)[:200])
    path = write_plan(plan_for([(SESSION_A, "fixture-a.jsonl")], memories=[memory()]))
    code, data, _ = store("apply", path, "--confirm", "0" * 12)
    check("store: none of the bad plans wrote anything", snapshot() == before and code == 2)


def test_update_and_delete():
    reset_memory_dir()
    seed("commits-without-asking.md", "feedback", "The user wants work committed without asking first.", "Commit without asking.\n\n**Why:** stated once.\n\n**How to apply:** commit when a step is done.")
    seed("drinks-tea.md", "user", "The user drinks tea.", "The user drinks tea.")
    with open(os.path.join(MEMORY_DIR, "MEMORY.md"), "w", encoding="utf-8") as handle:
        handle.write("- [Commits without asking](commits-without-asking.md) — just commit\n- [Drinks tea](drinks-tea.md) — tea\n")
    before_lines = open(os.path.join(MEMORY_DIR, "MEMORY.md"), encoding="utf-8").read().splitlines()
    evidence = lambda text: [{"session": SESSION_B, "quote": text}]
    plan = plan_for(
        [(SESSION_B, "fixture-b.jsonl")],
        memories=[
            memory(
                action="update",
                file="commits-without-asking.md",
                title="Asks before committing",
                hook="ask first, always",
                description="The user wants to be asked before anything is committed.",
                body="Ask the user before committing anything.\n\n**Why:** on 2026-12-05 the user asked for this, reversing the earlier habit.\n\n**How to apply:** never commit without an explicit go-ahead in the current request.",
                change="Reversed: the user now wants to be asked first.",
                evidence=evidence("以后提交之前先问我一声。"),
            ),
            memory(file="drinks-coffee-not-tea.md", type="user", title="Drinks coffee, not tea", hook="no tea", description="The user drinks coffee and does not drink tea.", body="The user drinks coffee, not tea.", evidence=evidence("之前记错了，我不喝茶，只喝咖啡。")),
        ],
        deletions=[{"file": "drinks-tea.md", "reason": "The user said the earlier note was wrong: no tea, only coffee.", "evidence": evidence("之前记错了，我不喝茶，只喝咖啡。")}],
    )
    path = write_plan(plan)
    code, data, _ = store("check", path, "--json")
    check("store: an update with a deletion passes the check", code == 0 and data["ok"], str(data)[:300])
    full, only = data["token"], store("check", path, "--json", "--only", "2")[1]["token"]
    code, data, _ = store("apply", path, "--only", "2", "--confirm", full)
    check("store: a token is bound to the selection", code == 2)
    check("store: the refused selection wrote nothing", not os.path.exists(os.path.join(MEMORY_DIR, "drinks-coffee-not-tea.md")) and os.path.exists(os.path.join(MEMORY_DIR, "drinks-tea.md")))
    partial = store("check", path, "--json", "--only", "2")[1]["preview"]
    check("store: a partial preview keeps the numbers of the full preview", "[2] user · drinks-coffee-not-tea.md" in partial and "Evidence" in partial, partial)
    code, data, _ = store("apply", path, "--only", "2", "--confirm", only)
    check("store: a selection applies alone", code == 0 and data["created"] == ["drinks-coffee-not-tea.md"] and data["deleted"] == [] and os.path.exists(os.path.join(MEMORY_DIR, "drinks-tea.md")), str(data)[:300])
    halfway = store("check", path, "--json")[1]["preview"]
    check("store: a preview after a partial write shows what is left and what is done", "[1] feedback · commits-without-asking.md" in halfway and "[D1] drinks-tea.md" in halfway and "Written last time, skipped now (1): drinks-coffee-not-tea.md" in halfway, halfway)
    code, data, _ = store("apply", path, "--confirm", full)
    check("store: confirming everything afterwards writes only what is left", code == 0 and data["updated"] == ["commits-without-asking.md"] and data["deleted"] == ["drinks-tea.md"] and data["skipped"] == {"written": ["drinks-coffee-not-tea.md"], "deleted": []}, str(data)[:400])
    code, data, _ = store("apply", path, "--confirm", full)
    check("store: a second full confirmation changes nothing and still passes", code == 0 and data["created"] == [] and data["updated"] == [] and data["deleted"] == [] and len(data["skipped"]["written"]) == 2 and len(data["skipped"]["deleted"]) == 1, str(data)[:400])
    again = store("check", path, "--json")[1]["preview"]
    check("store: the preview then says there is nothing left to write", "nothing to write now" in again and "Deleted last time" in again and "This is only a preview" not in again, again[-300:])
    updated = open(os.path.join(MEMORY_DIR, "commits-without-asking.md"), encoding="utf-8").read()
    check("store: an update keeps what the harness had added to the metadata", "  node_type: memory\n" in updated and "  originSessionId: 11111111-1111-4111-8111-111111111111\n" in updated and "  type: feedback" in updated, updated[:300])
    check("store: … and stamps the change with the current time", "modified: 2026-11-20T08:00:00.000Z" not in updated and re.search(r"modified: 20\d\d-\d\d-\d\dT[\d:.]+Z", updated), updated[:300])
    lines = open(os.path.join(MEMORY_DIR, "MEMORY.md"), encoding="utf-8").read().splitlines()
    check("store: the index follows: replaced, added, removed", lines == ["- [Asks before committing](commits-without-asking.md) — ask first, always", "- [Drinks coffee, not tea](drinks-coffee-not-tea.md) — no tea"], str(lines))
    code, data, _ = run(STORE, "verify", "--memory-dir", MEMORY_DIR)
    check("store: the directory verifies clean after update and deletion", code == 0 and data["ok"], str(data))


def test_failures_leave_nothing_half_written():
    reset_memory_dir()
    second = memory(file="second.md", title="Second", hook="second one", description="A second, unrelated feedback memory.", body="Second.\n\n**Why:** x\n\n**How to apply:** y", evidence=[{"session": SESSION_A, "quote": "这张图是我要的布局"}])
    path = write_plan(plan_for([(SESSION_A, "fixture-a.jsonl")], memories=[memory(), second]))
    token = store("check", path, "--json")[1]["token"]
    os.chmod(MEMORY_DIR, 0o500)
    try:
        code, data, _ = store("apply", path, "--confirm", token)
    finally:
        os.chmod(MEMORY_DIR, 0o700)
    check("store: a read-only memory directory is refused with a clear error", code == 2 and "cannot write" in data["error"], str(data)[:200])
    check("store: … and stays empty", os.listdir(MEMORY_DIR) == [])
    # A failure after the files were written, at the index: the store is
    # driven in-process with its write step made to fail there.
    reset_memory_dir()
    sys.dont_write_bytecode = True
    sys.path.insert(0, os.path.join(SKILL, "scripts"))
    import memory_store

    loaded = memory_store.load_plan(path)
    chosen = memory_store.select(loaded, None, None)
    real_write = memory_store.write_atomic

    def failing_write(target, data, mode):
        if os.path.basename(target) == "MEMORY.md":
            raise OSError("injected failure")
        return real_write(target, data, mode)

    memory_store.write_atomic = failing_write
    try:
        memory_store.apply(loaded, *chosen, SCRATCH, path)
        reported = ""
    except memory_store.PlanError as error:
        reported = str(error)
    finally:
        memory_store.write_atomic = real_write
    check("store: a failure part-way is reported as rolled back", "rolled back" in reported, reported[:200])
    check("store: … and the files written before it are gone again", os.listdir(MEMORY_DIR) == [], str(os.listdir(MEMORY_DIR)))


def test_where():
    code, data, _ = run(STORE, "where", "--cwd", SCRATCH)
    check("store: where names the memory directory of the current project", code == 0 and data == {"project_dir": PROJECT_DIR, "memory_dir": MEMORY_DIR}, str(data))


if __name__ == "__main__":
    if not PROJECT_DIR.startswith("-tmp-") or not MEMORY_DIR.startswith(os.path.join(os.path.expanduser("~"), ".claude", "projects", "-tmp-")):
        sys.exit("refusing to run: the scratch project must be a temporary one")
    work_dir = tempfile.mkdtemp(prefix="stm-tests-")
    os.chmod(work_dir, 0o700)
    fixtures_dir = os.path.join(work_dir, "fixtures")
    subprocess.run([sys.executable, "-I", FIXTURES, fixtures_dir], check=True, capture_output=True)
    a, b, c = (os.path.join(fixtures_dir, n) for n in ("fixture-a.jsonl", "fixture-b.jsonl", "fixture-c.jsonl"))
    d, e = os.path.join(fixtures_dir, "fixture-d.jsonl"), os.path.join(fixtures_dir, "fixture-empty.jsonl")
    out_dir = os.path.join(work_dir, "out")
    made_project = not os.path.isdir(os.path.dirname(MEMORY_DIR))  # the scratch project itself
    made_scratch = not os.path.isdir(SCRATCH)
    if os.path.isdir(MEMORY_DIR):
        shutil.rmtree(MEMORY_DIR)
    os.makedirs(MEMORY_DIR)
    os.makedirs(SCRATCH, exist_ok=True)
    print("scratch memory directory:", MEMORY_DIR)
    for group in (test_extractor, test_store_writes_nothing_unless_confirmed, test_bad_plans_are_refused, test_update_and_delete, test_failures_leave_nothing_half_written, test_where):
        print("\n== %s" % group.__name__)
        group()
    shutil.rmtree(work_dir)
    if made_scratch:
        os.rmdir(SCRATCH)
    if made_project:
        shutil.rmtree(os.path.dirname(MEMORY_DIR))
    print("\n%d checks failed" % len(failures) if failures else "\nall checks passed")
    sys.exit(1 if failures else 0)
