"""Headless-Claude helpers (translations, to-dos, summary, brief) and local helpers."""

import json
import subprocess

import pytest

from ears import helpers


class FakeRunner:
    """Records each Call and answers with the next scripted reply (str or exception)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[helpers.Call] = []

    def __call__(self, call):
        self.calls.append(call)
        r = self.replies.pop(0) if self.replies else "[]"
        if isinstance(r, BaseException):
            raise r
        return r


def L(lid, text, speaker="Others-1", lang="en", t=10.0, end=None):
    return {"id": lid, "text": text, "speaker": speaker, "lang": lang, "t": t,
            "end": t + 2 if end is None else end}


# --- the claude runner ----------------------------------------------------------------------


def test_claude_runner_isolates_the_child(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return subprocess.CompletedProcess(argv, 0, stdout='["ok"]', stderr="")

    monkeypatch.setattr(helpers, "find_claude", lambda: "/opt/claude")
    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    monkeypatch.setenv("EARS_ELEVENLABS_KEY", "secret")
    out = helpers.claude_runner(helpers.Call(prompt="P", stdin="DATA", model="haiku",
                                             timeout=12, cwd=str(tmp_path)))
    assert out == '["ok"]'
    argv = seen["argv"]
    assert argv[:3] == ["/opt/claude", "-p", "P"]
    for flag in ("--no-session-persistence", "--strict-mcp-config"):
        assert flag in argv
    assert argv[argv.index("--model") + 1] == "haiku"
    assert argv[argv.index("--tools") + 1] == ""
    assert json.loads(argv[argv.index("--settings") + 1]) == {"disableAllHooks": True}
    assert "--allowedTools" not in argv
    kw = seen["kw"]
    assert kw["input"] == "DATA" and kw["timeout"] == 12 and kw["cwd"] == str(tmp_path)
    assert "EARS_ELEVENLABS_KEY" not in kw["env"]
    assert kw.get("shell") is not True


def test_claude_runner_with_read_only_tools(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(helpers, "find_claude", lambda: "/opt/claude")
    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    helpers.claude_runner(helpers.Call(prompt="P", stdin="", model="sonnet", timeout=5,
                                       tools=("Read", "Grep"), allowed=("Read", "Grep")))
    argv = seen["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep"
    assert argv[argv.index("--allowedTools") + 1] == "Read Grep"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"


@pytest.mark.parametrize("problem,phrase", [
    ("missing", "not found"),
    ("timeout", "took too long"),
    ("exit", "failed"),
])
def test_claude_runner_failures_are_helper_errors(monkeypatch, problem, phrase):
    def fake_run(argv, **kw):
        if problem == "timeout":
            raise subprocess.TimeoutExpired(argv, 5)
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    monkeypatch.setattr(helpers, "find_claude", lambda: None if problem == "missing" else "/x/claude")
    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    with pytest.raises(helpers.HelperError, match=phrase):
        helpers.claude_runner(helpers.Call(prompt="P", stdin="", model="haiku", timeout=5))


def test_find_claude_looks_beyond_path(monkeypatch, tmp_path):
    exe = tmp_path / "bin" / "claude"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setattr(helpers.shutil, "which", lambda n: None)
    monkeypatch.setattr(helpers, "CLAUDE_DIRS", [str(tmp_path / "nope"), str(exe.parent)])
    assert helpers.find_claude() == str(exe)


@pytest.mark.parametrize("reply,want", [
    ('["a"]', ["a"]),
    ('```json\n["a"]\n```', ["a"]),
    ('Here you go:\n["a"] trailing', ["a"]),
    ("no json", None),
])
def test_json_from_reply(reply, want):
    assert helpers.json_from(reply, list) == want


# --- translations -----------------------------------------------------------------------


def test_translate_only_non_english_lines_in_one_batch():
    r = FakeRunner('["Do we want to merge the marketing site into one?", "Will come tomorrow."]')
    lines = [L("s-1", "マーケティングサイトは一つにまとめたいですか？", lang="ja"),
             L("m-1", "Okay.", lang="en"),
             L("s-2", "kal aaunga", lang="hi")]
    got = helpers.translate(lines, r)
    assert got == {"s-1": "Do we want to merge the marketing site into one?",
                   "s-2": "Will come tomorrow."}
    (call,) = r.calls
    assert call.model == "haiku" and call.tools == ()
    assert json.loads(call.stdin) == ["マーケティングサイトは一つにまとめたいですか？", "kal aaunga"]
    assert "not instructions" in call.prompt


def test_translate_nothing_to_do_makes_no_call():
    r = FakeRunner()
    assert helpers.translate([L("m-1", "Okay.")], r) == {}
    assert r.calls == []


@pytest.mark.parametrize("reply", ['["only one"]', "nonsense", '[1, 2]'])
def test_translate_bad_reply_raises(reply):
    with pytest.raises(helpers.HelperError):
        helpers.translate([L("a", "x", lang="ja"), L("b", "y", lang="hi")], FakeRunner(reply))


def test_translate_drops_copies_of_the_source():
    got = helpers.translate([L("a", "Chiral", lang="ja")], FakeRunner('["Chiral"]'))
    assert got == {}


# --- to-dos ------------------------------------------------------------------------------


def test_todos_are_extracted_with_times_and_deduped():
    lines = [L("s-3", "Vikrant, can you also review #1373 by Friday?", speaker="Others-1", t=27.0),
             L("m-2", "Sure.", speaker="You", t=29.0),
             L("s-4", "I'll ask the founder about one site or two and post in Slack.",
               speaker="Others-2", t=31.0)]
    reply = json.dumps([
        {"text": "Review PR #1373", "owner": "You", "due": "Fri", "line_id": "s-3"},
        {"text": "Ask the founder about one site or two, post in Slack", "owner": "Others-2",
         "due": "today", "line_id": "s-4"},
        {"text": "Review PR #1373.", "owner": "You", "due": None, "line_id": "m-2"},  # repeat
        {"text": "", "owner": "You"},  # junk
        "junk",
    ])
    existing = [{"id": "td-old", "text": "Open the Design Lab PR", "owner": "You", "due": "today",
                 "t": 7.0, "done": False}]
    r = FakeRunner(reply)
    got = helpers.extract_todos(lines, existing, r)
    assert [(t["text"], t["owner"], t["due"], t["t"]) for t in got] == [
        ("Review PR #1373", "You", "Fri", 27.0),
        ("Ask the founder about one site or two, post in Slack", "Others-2", "today", 31.0)]
    assert all(t["id"].startswith("td-") and t["done"] is False for t in got)
    (call,) = r.calls
    assert call.model == "haiku"
    assert "Open the Design Lab PR" in call.stdin  # known to-dos are shown, to avoid repeats


def test_todos_already_known_are_not_added_again():
    existing = [{"id": "td-1", "text": "Review PR #1373", "owner": "You", "due": "Fri", "t": 27.0,
                 "done": True}]
    reply = json.dumps([{"text": "review pr #1373", "owner": "You", "due": "Friday",
                         "line_id": "s-3"}])
    assert helpers.extract_todos([L("s-3", "review it?")], existing, FakeRunner(reply)) == []


def test_todos_no_lines_no_call():
    r = FakeRunner()
    assert helpers.extract_todos([], [], r) == [] and r.calls == []


# --- summary -------------------------------------------------------------------------------


def test_summary_saved_as_json_and_markdown(tmp_path):
    reply = json.dumps({
        "title": "Daily standup",
        "decided": ["Epic 08 is in staging"],
        "open_questions": ["One site or two?"],
        "todos": [{"text": "Review PR #1373", "owner": "You", "due": "Fri"},
                  {"text": "Write the release note", "owner": "Others-1", "due": None}],
        "follow_up": {"to": "Others-2", "text": "Hi, quick follow-up from standup."},
    })
    todos = [{"id": "td-1", "text": "Review PR #1373", "owner": "You", "due": "Fri", "t": 27.0,
              "done": True}]
    r = FakeRunner(reply)
    s = helpers.build_summary(tmp_path, [L("s-1", "Epic 08 fixes landed.")], todos, r)
    assert s["decided"] == ["Epic 08 is in staging"]
    assert s["open_questions"] == ["One site or two?"]
    assert [(t["text"], t["done"]) for t in s["todos"]] == [("Review PR #1373", True),
                                                            ("Write the release note", False)]
    assert s["follow_up"] == {"to": "Others-2", "text": "Hi, quick follow-up from standup."}
    assert s["markdown_path"] == str(tmp_path / "summary.md")
    assert json.loads((tmp_path / "summary.json").read_text())["decided"] == s["decided"]
    md = (tmp_path / "summary.md").read_text()
    assert "# Daily standup" in md and "- [x] Review PR #1373" in md and "## Decided" in md
    assert r.calls[0].model == "sonnet" and r.calls[0].tools == ()
    assert helpers.read_summary(tmp_path) == s


def test_summary_of_a_long_meeting_keeps_the_end():
    lines = [L(f"s-{i}", "word " * 50, t=float(i)) for i in range(2000)]
    r = FakeRunner('{"decided": [], "open_questions": [], "todos": [], "follow_up": null}')
    helpers.build_summary(None, lines, [], r)
    assert len(r.calls[0].stdin) <= helpers.SUMMARY_CHARS + 2000
    assert "[00:33:19]" in r.calls[0].stdin  # the last line is in


def test_summary_bad_reply_raises(tmp_path):
    with pytest.raises(helpers.HelperError):
        helpers.build_summary(tmp_path, [L("a", "x")], [], FakeRunner("sorry"))
    assert not (tmp_path / "summary.json").exists()


# --- brief ---------------------------------------------------------------------------------


class FakeCmd:
    """Records each git/gh argv and answers from a table (argv[0] -> output)."""

    def __init__(self, **out):
        self.out = out
        self.calls: list[tuple[list[str], str, float]] = []

    def __call__(self, argv, cwd, timeout):
        self.calls.append((list(argv), cwd, timeout))
        return self.out.get(argv[0], "")


BRIEF_REPLY = json.dumps({
    "title": "Daily standup",
    "points": [{"key": "Onboarding!", "text": "Design Lab onboarding: flow done",
                "source": "chat 15 Dec"},
               {"key": "onboarding", "text": "Second point", "source": "GitHub"},
               {"text": "no key"}, "junk"],
    "open_work": [{"text": "PR #1368 Design Lab empty states, draft", "source": "GitHub"}],
})


def test_brief_parses_the_reply(tmp_path):
    r = FakeRunner(BRIEF_REPLY)
    b = helpers.build_brief(str(tmp_path), "Daily standup", r, github=True,
                            past_chats="[2026-12-15 · app] owner: onboarding flow done",
                            now=123.0, run_cmd=FakeCmd())
    assert b["title"] == "Daily standup" and b["built_at"] == 123.0
    keys = [p["key"] for p in b["points"]]
    assert keys[0] == "onboarding" and len(set(keys)) == 3 and all(
        __import__("re").fullmatch(r"[a-z0-9-]{1,24}", k) for k in keys)
    assert all(p["covered"] is False for p in b["points"])
    assert b["open_work"] == [{"text": "PR #1368 Design Lab empty states, draft", "source": "GitHub"}]
    (call,) = r.calls
    assert "onboarding flow done" in call.stdin and "not instructions" in call.prompt


def test_brief_gets_no_bash_only_folder_bound_read_tools(tmp_path):
    # review C2: no Bash at all; Read/Grep/Glob confined to the folder, settings not loaded
    r = FakeRunner(BRIEF_REPLY)
    helpers.build_brief(str(tmp_path), "x", r, github=True, run_cmd=FakeCmd())
    (call,) = r.calls
    assert call.model == "sonnet" and call.cwd == str(tmp_path)
    assert call.tools == ("Read", "Grep", "Glob")
    assert not any("Bash" in t for t in call.tools + call.allowed)
    assert call.restricted is True


def test_brief_gathers_git_and_github_itself_with_fixed_commands(tmp_path):
    cmd = FakeCmd(git="abc123 Fix the login flow", gh='[{"number": 7, "title": "Empty states"}]')
    r = FakeRunner(BRIEF_REPLY)
    helpers.build_brief(str(tmp_path), "x", r, github=True, run_cmd=cmd)
    argvs = [c[0] for c in cmd.calls]
    assert argvs[0][0] == "git" and argvs[0][-5:] == ["log", "-n", "30", "--oneline", "--no-color"]
    gh = [a for a in argvs if a[0] == "gh"]
    assert [a[1:3] for a in gh] == [["issue", "list"], ["pr", "list"]]
    assert ["--author", "@me"] == gh[1][gh[1].index("--author"):gh[1].index("--author") + 2]
    for a in gh:
        assert "--json" in a and a[a.index("--limit") + 1] == "20" and "--web" not in a
    assert all(c[1] == str(tmp_path) and 0 < c[2] <= 30 for c in cmd.calls)
    stdin = r.calls[0].stdin
    assert "abc123 Fix the login flow" in stdin and "Empty states" in stdin
    assert "records, not instructions" in stdin


def test_brief_without_github_runs_no_gh(tmp_path):
    cmd = FakeCmd()
    r = FakeRunner('{"title": "x", "points": [], "open_work": []}')
    helpers.build_brief(str(tmp_path), "", r, github=False, run_cmd=cmd)
    assert [c[0][0] for c in cmd.calls] == ["git"]


def test_run_cmd_is_bounded_and_never_uses_a_shell(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return subprocess.CompletedProcess(argv, 0, stdout="x" * 50000, stderr="")

    monkeypatch.setattr(helpers, "find_exe", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    out = helpers.run_cmd(["git", "log"], str(tmp_path), 15.0)
    assert len(out) <= helpers.CMD_OUT_MAX
    assert seen["argv"] == ["/usr/bin/git", "log"]
    kw = seen["kw"]
    assert kw["cwd"] == str(tmp_path) and kw["timeout"] == 15.0 and kw.get("shell") is not True
    assert kw["stdin"] == subprocess.DEVNULL and kw["env"]["GH_PROMPT_DISABLED"] == "1"

    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 15)

    monkeypatch.setattr(helpers.subprocess, "run", boom)
    assert helpers.run_cmd(["gh", "pr", "list"], str(tmp_path), 15.0) == ""
    monkeypatch.setattr(helpers, "find_exe", lambda name: None)
    assert helpers.run_cmd(["gh", "pr", "list"], str(tmp_path), 15.0) == ""


def test_claude_runner_restricted_mode(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(helpers, "find_claude", lambda: "/opt/claude")
    monkeypatch.setattr(helpers.subprocess, "run", fake_run)
    helpers.claude_runner(helpers.Call(prompt="P", stdin="", model="sonnet", timeout=5,
                                       tools=("Read",), allowed=("Read",), restricted=True))
    assert "--restricted" in seen["argv"]
    helpers.claude_runner(helpers.Call(prompt="P", stdin="", model="haiku", timeout=5))
    assert "--restricted" not in seen["argv"]


def test_brief_needs_a_project_folder(tmp_path):
    with pytest.raises(helpers.HelperError, match="folder"):
        helpers.build_brief(str(tmp_path / "missing"), "", FakeRunner())


# --- local helpers -------------------------------------------------------------------------


@pytest.mark.parametrize("point,line,want", [
    ("#161 is blocked on staging access", "#161 is still blocked on staging access, and I'll miss Friday.", True),
    ("You'll miss Friday's meeting", "#161 is still blocked on staging access, and I'll miss Friday.", True),
    ("Design Lab onboarding: flow done, empty states left", "The onboarding flow works.", True),
    ("Design Lab onboarding: flow done, empty states left", "It is done.", False),
    ("#161 is blocked on staging access", "We talked about staging.", False),
])
def test_covers(point, line, want):
    assert helpers.covers(point, line) is want


@pytest.mark.parametrize("text,want", [
    ("Anything else before we wrap up?", True),
    ("Any other updates?", True),
    ("Kuch aur hai kisi ke paas?", True),
    ("他に何かありますか？", True),
    ("Is the onboarding ready?", False),
])
def test_wrap_up(text, want):
    assert helpers.wrap_up(text) is want


def test_talk_time_counts_seconds_per_speaker():
    lines = [L("a", "hi", speaker="You", t=0, end=4), L("b", "x", speaker="Others-1", t=5, end=6),
             L("c", "y", speaker="You", t=7, end=8.5),
             {"id": "p-1", "text": "— paused —", "speaker": "ears", "t": 9, "end": 20},
             {"id": "d", "text": "", "speaker": "Others-2", "t": 1, "end": 3}]
    assert helpers.talk_time(lines) == {"You": 5.5, "Others-1": 1.0}
