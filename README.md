# session-to-memory

A personal slash command: it distills **what the user actually said** in Claude Code session files into long-term memories, shows a preview first, and writes them into that project's memory directory after confirmation.

## Install

The [`skills`](https://www.skills.sh/docs/cli) CLI installs this repository as a Claude Code skill. It needs Node.js 22.20 or later; Claude Code, `python3` and `git` must be on your `PATH`.

```bash
# this project only: ./.claude/skills/session-to-memory
npx skills add unfallenwill/session-to-memory -a claude-code

# every project: ~/.claude/skills/session-to-memory
npx skills add unfallenwill/session-to-memory -g -a claude-code

# no prompts, for scripts and CI
npx -y skills add unfallenwill/session-to-memory -a claude-code -y
```

`-a claude-code` picks Claude Code, `-g` switches from project to global scope, and `-y` skips the confirmation prompts. The repository holds one skill, so there is nothing to choose.

A project install copies the repository to `./.claude/skills/session-to-memory/` (`SKILL.md`, `scripts/`, `tests/`, this README) and writes `skills-lock.json`, which records the installed commit. A global install copies it to `~/.claude/skills/session-to-memory/`.

Check that it is there, then use it from Claude Code:

```bash
npx skills list        # add -g to list global skills
```

`npx skills list` prints `session-to-memory` with `Agents: Claude Code`. In Claude Code, run `/session-to-memory --list`.

Update and remove:

```bash
npx skills check                      # is a newer commit available?
npx skills update session-to-memory
npx skills remove session-to-memory   # add -g for a global install
```

The CLI sends anonymous usage telemetry by default; set `DISABLE_TELEMETRY=1` to turn it off.

## Usage

```
/session-to-memory --list                         list the current project's recent sessions, pick one
/session-to-memory <session file.jsonl>…          extract, distill, preview (writes nothing)
/session-to-memory ~/.claude/projects/<project directory>/   process every session in that project directory
/session-to-memory --write                        confirm: write everything
/session-to-memory --write 1 3                    write only memories 1 and 3
/session-to-memory --delete D1                    delete only old memory D1
```

After the preview you can also reply "write all" or "write 1 3". "ok" or "go on" is not a confirmation.

Where it writes: if the session file is under `~/.claude/projects/<project directory>/`, it goes into that project's memory directory, whichever project you are currently in; an exported or copied session file goes into the current project.

The skill talks to the user in whatever language they use, while memory bodies themselves are always written in English.

## How it works

1. **Extract** (`scripts/extract.py`): session files are JSONL, and most records are not the user's words. Tool results, harness notifications, pasted content and messages from other agents are mixed in (many also stored as `user` records), and the same message appears several times. The script keeps only what the user actually typed, commands run with `!`, and answers in the question dialog, in time order and deduplicated, and writes compact digests. The largest session files (about 60 MB) finish in 0.2 seconds; the raw text never enters the conversation.
2. **Distill** (the model, following the rules in `SKILL.md`): read the digests and existing memories, and write a plan: which memories to create or update, which to delete, which are uncertain. Each item carries a quote of the user's own words as evidence.
3. **Preview** (`scripts/memory_store.py check`): check the plan — the quoted evidence really is among the user's own words in the session; format, links, index; credentials. If anything is wrong, no preview. It writes no file.
4. **Write** (`apply`): requires the confirmation token `check` printed. Files first, index last; a failure part-way restores the previous state.

## Tests

```
python3 -I tests/run_tests.py
```

It touches only two things: the synthetic sessions made by `tests/make_fixtures.py`, and the scratch project `-tmp-session-to-memory-test` (`~/.claude/projects/-tmp-session-to-memory-test`, wiped and recreated on every run, removed afterwards). No real memory directory is touched.

## Known limits

- The session file format was verified only on Claude Code 2.1.335 (Linux) on this machine; with another version, check the extraction against the "recognized user messages" in the preview.
- Distillation is done by the model: what is remembered, and how much, depends on the model, and is deliberately conservative: decisions already written into repository files during the conversation are not remembered. What the script guarantees: every item rests on the user's own words, contains no credentials, is correctly formatted, and nothing is written without confirmation.
- Pasted content does not go into the digests by default; a message with only a paste and no words of the user's own leaves nothing behind.
- Only one project's sessions can be processed at a time.
- On a turn where the user replies directly "write all", Claude Code shows its usual permission prompt (for invoking the skill and running scripts); confirming with `/session-to-memory --write` does not.
- If no confirmation ever comes after the preview, the digests stay in a private temporary directory under `/tmp` (`session-to-memory-…`), readable only by the user, and disappear on reboot.
