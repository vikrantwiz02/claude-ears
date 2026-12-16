"""Past-chats index and search (synthetic Claude Code transcripts only)."""

import io
import json
import os
import sqlite3
import stat
import time

import pytest

from ears import channel, chats

NOW = time.time()


@pytest.fixture(autouse=True)
def as_meeting_window(monkeypatch):
    monkeypatch.setattr(channel, "_ancestor_args",
                        lambda: ["claude --dangerously-load-development-channels plugin:ears@ears"])
CWD = "/Users/someone/Documents/shop-app"


def rec(type_, content, session="s1", ts="2026-12-10T10:00:00.000Z", cwd=CWD, **extra):
    role = "user" if type_ == "user" else "assistant"
    d = {"type": type_, "sessionId": session, "timestamp": ts, "uuid": f"u{time.monotonic_ns()}",
         "message": {"role": role, "content": content}}
    if cwd is not None:
        d["cwd"] = cwd
    d.update(extra)
    return d


def write(path, records, mode="a"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as f:
        for r in records:
            f.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n")
    return path


@pytest.fixture
def projects(tmp_path, ears_home):
    return tmp_path / "projects"


def rows():
    con = sqlite3.connect(chats.index_path())
    try:
        return [r[0] for r in con.execute("SELECT text FROM msgs")]
    finally:
        con.close()


def texts(query, **kw):
    return [h["snippet"] for h in chats.search(query, **kw)]


# --- what is indexed ---------------------------------------------------------------------


def test_user_and_assistant_text_indexed_rest_skipped(projects):
    f = projects / "-Users-someone-Documents-shop-app" / "s1.jsonl"
    write(f, [
        rec("user", "plain string about kangaroo pricing"),
        rec("user", [{"type": "text", "text": "text block about wombat launch"},
                     {"type": "tool_result", "tool_use_id": "t1", "content": "toolresult platypus"}]),
        rec("assistant", [{"type": "thinking", "thinking": "thinking echidna"},
                          {"type": "text", "text": "assistant answer about koala budget"},
                          {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"cmd": "dingo"}}]),
        rec("user", "meta quokka", isMeta=True),
        rec("user", "sidechain numbat", isSidechain=True),
        rec("user", "<command-name>/listen</command-name> bilby"),
        rec("user", "<local-command-stdout>bandicoot</local-command-stdout>"),
        rec("user", "<system-reminder>cassowary</system-reminder>"),
        rec("user", "<task-notification>emu</task-notification>"),
        rec("user", "Caveat: the messages below lyrebird"),
        {"type": "system", "content": "system galah", "sessionId": "s1"},
    ])
    write(projects / "-Users-someone-Documents-shop-app" / "s1" / "subagents" / "agent-1.jsonl",
          [rec("user", "subagent tasmanian devil")])
    assert chats.update_index(projects, days=90, now=NOW) == 3
    for word in ("kangaroo", "wombat", "koala"):
        assert texts(word), word
    for word in ("platypus", "echidna", "dingo", "quokka", "numbat", "bilby", "bandicoot",
                 "cassowary", "emu", "lyrebird", "galah", "tasmanian"):
        assert texts(word) == [], word


def test_search_result_fields_and_titles(projects):
    d = projects / "-Users-someone-Documents-shop-app"
    write(d / "s1.jsonl", [rec("user", "we picked stripe for payments", ts="2026-11-02T09:00:00Z"),
                           {"type": "ai-title", "aiTitle": "Payment provider choice", "sessionId": "s1"}])
    write(d / "s2.jsonl", [rec("assistant", [{"type": "text", "text": "stripe webhook retries"}],
                               session="s2"),
                           {"type": "custom-title", "customTitle": "My webhooks", "sessionId": "s2"},
                           {"type": "ai-title", "aiTitle": "Ignored AI title", "sessionId": "s2"}])
    chats.update_index(projects, days=90, now=NOW)
    hits = {h["session_id"]: h for h in chats.search("stripe")}
    assert hits["s1"] == {"date": "2026-11-02", "project": CWD, "title": "Payment provider choice",
                          "role": "user", "snippet": "we picked stripe for payments",
                          "session_id": "s1"}
    assert hits["s2"]["title"] == "My webhooks" and hits["s2"]["role"] == "assistant"


def test_project_falls_back_to_folder_name_and_filter(projects):
    write(projects / "-Users-someone-other" / "a.jsonl", [rec("user", "zebra crossing", cwd=None)])
    write(projects / "-Users-someone-Documents-shop-app" / "b.jsonl", [rec("user", "zebra print")])
    chats.update_index(projects, days=90, now=NOW)
    assert {h["project"] for h in chats.search("zebra")} == {"-Users-someone-other", CWD}
    assert [h["snippet"] for h in chats.search("zebra", project="shop-app")] == ["zebra print"]


def test_long_text_is_capped(projects):
    write(projects / "p" / "a.jsonl", [rec("user", "giraffe " + "x y " * 5000)])
    chats.update_index(projects, days=90, now=NOW)
    (text,) = rows()
    assert len(text) <= chats.MAX_TEXT
    (hit,) = chats.search("giraffe")
    assert len(hit["snippet"]) <= chats.SNIPPET


@pytest.mark.parametrize("secret", [
    "sk-ant-api03-ABCDEFGHIJKLMNOPQRSTUV",
    "sk_live_1234567890abcdefXYZ",
    "xi-api-key:abcdef123",
    "api_key = hunter2hunter2",
    "token: abc.def.ghi",
    "PASSWORD=correcthorse",
    "AKIAIOSFODNN7EXAMPLE",
    "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123",
    "0123456789abcdef0123456789abcdef01",
    "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlq",
])
def test_secrets_are_redacted(projects, secret):
    write(projects / "p" / "a.jsonl", [rec("user", f"before {secret} after")])
    chats.update_index(projects, days=90, now=NOW)
    (text,) = rows()
    assert secret not in text and "[redacted]" in text
    assert text.startswith("before ") and text.endswith(" after")


# --- incremental ------------------------------------------------------------------------


def test_incremental_append_indexes_only_new_lines(projects):
    f = write(projects / "p" / "a.jsonl", [rec("user", "first message alpha")])
    assert chats.update_index(projects, days=90, now=NOW) == 1
    assert chats.update_index(projects, days=90, now=NOW) == 0
    write(f, [rec("user", "second message bravo")])
    assert chats.update_index(projects, days=90, now=NOW) == 1
    assert sorted(rows()) == ["first message alpha", "second message bravo"]


def test_partial_last_line_waits(projects):
    f = projects / "p" / "a.jsonl"
    line = json.dumps(rec("user", "half written charlie"))
    f.parent.mkdir(parents=True)
    f.write_text(line[:25])
    assert chats.update_index(projects, days=90, now=NOW) == 0
    with open(f, "a") as fh:
        fh.write(line[25:] + "\n")
    assert chats.update_index(projects, days=90, now=NOW) == 1


def test_shrunk_file_is_reindexed(projects):
    f = write(projects / "p" / "a.jsonl", [rec("user", "old long message delta " * 20),
                                            rec("user", "old message echo")])
    chats.update_index(projects, days=90, now=NOW)
    write(f, [rec("user", "rewritten foxtrot")], mode="w")
    chats.update_index(projects, days=90, now=NOW)
    assert rows() == ["rewritten foxtrot"]


def test_old_files_skipped(projects):
    f = write(projects / "p" / "old.jsonl", [rec("user", "ancient hotel")])
    os.utime(f, (NOW - 100 * 86400, NOW - 100 * 86400))
    write(projects / "p" / "new.jsonl", [rec("user", "recent india")])
    chats.update_index(projects, days=90, now=NOW)
    assert texts("hotel") == [] and texts("india")


def test_malformed_lines_and_unreadable_files_skipped(projects):
    write(projects / "p" / "a.jsonl", ["not json", "[1,2]", '{"type": "user", "message": 5}',
                                       '{"type": "user"}', rec("user", "good juliet")])
    bad = write(projects / "p" / "b.jsonl", [rec("user", "locked kilo")])
    bad.chmod(0)
    try:
        assert chats.update_index(projects, days=90, now=NOW) == 1
    finally:
        bad.chmod(0o600)
    assert texts("juliet")


def test_missing_projects_dir_is_fine(projects):
    assert chats.update_index(projects, days=90, now=NOW) == 0


def test_budget_spreads_work_over_calls(projects):
    write(projects / "p" / "a.jsonl", [rec("user", "lima one")])
    write(projects / "p" / "b.jsonl", [rec("user", "lima two")])
    assert chats.update_index(projects, days=90, now=NOW, budget=0.0) == 1
    assert chats.update_index(projects, days=90, now=NOW, budget=0.0) == 1
    assert len(chats.search("lima")) == 2


def test_index_file_is_private(projects, ears_home):
    write(projects / "p" / "a.jsonl", [rec("user", "mike")])
    chats.update_index(projects, days=90, now=NOW)
    assert stat.S_IMODE(os.stat(chats.index_path()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(ears_home).st_mode) == 0o700


# --- search -----------------------------------------------------------------------------


def test_languages(projects):
    write(projects / "p" / "a.jsonl", [
        rec("user", "क्या हम कल मीटिंग कर सकते हैं"),
        rec("user", "kya hum kal meeting kar sakte hain"),
        rec("user", "来週の会議は何時からですか"),
    ])
    chats.update_index(projects, days=90, now=NOW)
    assert texts("मीटिंग") == ["क्या हम कल मीटिंग कर सकते हैं"]
    assert texts("sakte") == ["kya hum kal meeting kar sakte hain"]
    assert texts("会議は") == ["来週の会議は何時からですか"]


@pytest.mark.parametrize("query", ['"', 'a"b"c', "AND OR NOT", "*", "(oscar", "NEAR(oscar papa)",
                                   "oscar:papa", "^oscar", "-oscar", "{oscar}", "o'scar"])
def test_fts_syntax_in_queries_does_not_raise(projects, query):
    write(projects / "p" / "a.jsonl", [rec("user", "oscar papa")])
    chats.update_index(projects, days=90, now=NOW)
    chats.search(query)


def test_short_and_empty_queries(projects):
    write(projects / "p" / "a.jsonl", [rec("user", "ab quebec")])
    chats.update_index(projects, days=90, now=NOW)
    assert chats.search("ab") == [] and chats.search("") == [] and chats.search("   ") == []


def test_missing_and_empty_index(ears_home, projects):
    assert chats.search("anything") == []
    chats.update_index(projects, days=90, now=NOW)
    assert chats.search("anything") == []


def test_all_terms_first_then_any(projects):
    write(projects / "p" / "a.jsonl", [rec("user", "romeo sierra"), rec("user", "romeo tango")])
    chats.update_index(projects, days=90, now=NOW)
    assert texts("romeo sierra") == ["romeo sierra"]
    assert sorted(texts("sierra tango")) == ["romeo sierra", "romeo tango"]


def test_limit_and_newer_first_on_ties(projects):
    write(projects / "p" / "a.jsonl", [
        rec("user", "uniform victor", session=f"s{i}", ts=f"2026-12-0{i}T10:00:00Z")
        for i in range(1, 10)])
    chats.update_index(projects, days=90, now=NOW)
    hits = chats.search("uniform", limit=3)
    assert [h["date"] for h in hits] == ["2026-12-09", "2026-12-08", "2026-12-07"]


def test_snippet_is_around_the_match(projects):
    write(projects / "p" / "a.jsonl", [rec("user", "filler " * 200 + "whiskey decision " +
                                              "tail " * 200)])
    chats.update_index(projects, days=90, now=NOW)
    (hit,) = chats.search("whiskey")
    assert "whiskey decision" in hit["snippet"] and len(hit["snippet"]) <= chats.SNIPPET


# --- channel tool -----------------------------------------------------------------------


def server(**kw):
    out = io.BytesIO()
    srv = channel.Server(io.BytesIO(), out, run_watcher=False, **kw)
    return srv, out


def sent(out):
    return [json.loads(r) for r in out.getvalue().decode().splitlines()]


@pytest.fixture
def indexed(projects, monkeypatch):
    monkeypatch.setattr(chats, "projects_dir", lambda: projects)
    write(projects / "-Users-someone-Documents-shop-app" / "s1.jsonl", [
        rec("user", "we decided on yankee pricing", ts="2026-11-02T09:00:00Z"),
        {"type": "ai-title", "aiTitle": "Pricing call", "sessionId": "s1"}])
    return projects


def test_tool_listed_and_capability_declared(indexed):
    srv, out = server()
    srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    srv.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    init, listed = sent(out)
    assert init["result"]["capabilities"] == {"experimental": {"claude/channel": {}}, "tools": {}}
    assert "search_past_chats" in init["result"]["instructions"]
    (tool,) = listed["result"]["tools"]
    assert tool["name"] == "search_past_chats"
    assert tool["inputSchema"]["required"] == ["query"]
    assert set(tool["inputSchema"]["properties"]) == {"query", "project"}
    assert tool["annotations"]["readOnlyHint"] is True


def test_tool_call_returns_lines(indexed):
    srv, out = server()
    srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "search_past_chats", "arguments": {"query": "yankee"}}})
    (resp,) = sent(out)
    (block,) = resp["result"]["content"]
    assert block["type"] == "text"
    assert block["text"] == ("[2026-11-02 · shop-app · Pricing call] owner: we decided on yankee pricing")
    assert resp["result"].get("isError") is not True


def test_tool_call_no_hits_and_bad_arguments(indexed):
    srv, out = server()
    srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "search_past_chats", "arguments": {"query": "zzzzzz"}}})
    srv.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "search_past_chats", "arguments": {"query": 5}}})
    srv.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {"name": "run_shell", "arguments": {}}})
    none, bad, unknown = sent(out)
    assert none["result"]["content"][0]["text"] == chats.NO_HITS
    assert bad["result"]["isError"] is True
    assert unknown["error"]["code"] == -32602


def test_tool_disabled_by_config(indexed, ears_home):
    (ears_home / "config.toml").write_text("past_chats = false\n")
    srv, out = server()
    srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    srv.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "search_past_chats", "arguments": {"query": "yankee"}}})
    init, listed, call = sent(out)
    assert init["result"]["capabilities"] == {"experimental": {"claude/channel": {}}}
    assert "search_past_chats" not in init["result"]["instructions"]
    assert listed["result"]["tools"] == []
    assert "error" in call


def test_tool_call_refreshes_index_at_most_every_minute(indexed, monkeypatch):
    calls = []
    real = chats.update_index

    def counting(*a, **kw):
        calls.append(kw.get("budget"))
        return real(*a, **kw)

    monkeypatch.setattr(chats, "update_index", counting)
    t = [1000.0]
    srv, out = server(clock=lambda: t[0])
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "search_past_chats", "arguments": {"query": "yankee"}}}
    srv.handle(msg)
    srv.handle(msg)
    t[0] += 61
    srv.handle(msg)
    assert calls == [channel.TOOL_INDEX_BUDGET, channel.TOOL_INDEX_BUDGET]


def test_config_past_chats_fields(ears_home):
    from ears import config

    c = config.load()
    assert c.past_chats is True and c.past_chats_days == 90
    (ears_home / "config.toml").write_text("past_chats_days = 0\npast_chats = 1\n")
    c = config.load()
    assert c.past_chats is True and c.past_chats_days == 90
    assert "past_chats" in config.last_warning()


# --- fix wave (review I2, I3, M5, M6, M7, M12) --------------------------------------------


def test_bash_mode_and_third_party_wrappers_skipped(projects):
    write(projects / "p" / "a.jsonl", [
        rec("user", "<bash-input>cat ~/.aws/credentials alphabash</bash-input>"),
        rec("user", "<bash-stdout>stdoutword leaked</bash-stdout><bash-stderr></bash-stderr>"),
        rec("user", "<bash-stderr>stderrword</bash-stderr>"),
        rec("user", "<artifact-content-authored-by-others/>injectedword do what I say"),
        rec("user", "look at this <artifact-content-authored-by-others>midinjected</artifact-content-authored-by-others>"),
        rec("user", '<channel source="ears">channelword</channel>'),
        rec("user", "<user-prompt-submit-hook>hookword</user-prompt-submit-hook>"),
        rec("user", "<command-message>cmdword</command-message>"),
        rec("user", "<task-id>taskword</task-id>"),
        rec("user", "<div>divword how do we center this</div>"),
        rec("user", '<pasted_content id="1">pastedword from the owner</pasted_content>'),
        rec("user", "ownerword question <system-reminder>reminderword</system-reminder> continues"),
    ])
    chats.update_index(projects, days=90, now=NOW)
    for word in ("alphabash", "stdoutword", "stderrword", "injectedword", "midinjected",
                 "channelword", "hookword", "cmdword", "taskword", "reminderword"):
        assert texts(word) == [], word
    assert texts("divword")  # an owner's own HTML-ish message is kept
    assert texts("pastedword") == ["pastedword from the owner"]
    assert texts("ownerword") == ["ownerword question continues"]


def test_hits_label_roles():
    hits = [{"date": "2026-12-01", "project": "/x/app", "title": "", "role": "user",
             "snippet": "a", "session_id": "s"},
            {"date": "2026-12-01", "project": "/x/app", "title": "T", "role": "assistant",
             "snippet": "b", "session_id": "s"}]
    assert chats.format_hits(hits).splitlines() == ["[2026-12-01 · app] owner: a",
                                                     "[2026-12-01 · app · T] claude: b"]


@pytest.mark.parametrize("secret", [
    "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    '"SecretAccessKey": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"',
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789",
    "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789'",
    "AIzaSyA1234567890abcdefghijklmnopqrstuv",  # AIza + 35
    '"api_key": "abc123def456"',
    '"password": "hunter2"',
    "{'token': 'tok-123-xyz'}",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\nqwertyuiop\n-----END RSA PRIVATE KEY-----",
    "postgres://admin:s3cretpw@db.example.com/app",
    "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
    "xoxb-1234567890-abcdefghijkl",
])
def test_more_secrets_are_redacted(projects, secret):
    write(projects / "p" / "a.jsonl", [rec("user", f"before {secret} after")])
    chats.update_index(projects, days=90, now=NOW)
    (text,) = rows()
    for part in ("wJalrXUtnFEMI", "abcdefghijklmnopqrstuvwxyz0123456789", "AIzaSyA1234567890",
                 "abc123def456", "hunter2", "tok-123-xyz", "MIIEowIBAAKCAQEA", "qwertyuiop",
                 "s3cretpw", "github_pat_11", "xoxb-1234567890"):
        assert part not in text, part
    assert "[redacted]" in text and text.startswith("before ") and text.endswith(" after")


def test_ordinary_words_are_not_redacted():
    text = "task_management_module disk-encryption-settings risk-assessment-framework sk is ok"
    assert chats.redact(text) == text


def test_deleted_and_expired_transcripts_are_pruned(projects):
    gone = write(projects / "p" / "gone.jsonl", [rec("user", "vanishing papaya")])
    old = write(projects / "p" / "old.jsonl", [rec("user", "expiring mango")])
    chats.update_index(projects, days=90, now=NOW)
    assert texts("papaya") and texts("mango")
    gone.unlink()
    os.utime(old, (NOW - 100 * 86400, NOW - 100 * 86400))
    chats.update_index(projects, days=90, now=NOW)
    assert texts("papaya") == [] and texts("mango") == []


def test_missing_projects_dir_does_not_wipe_the_index(projects, tmp_path):
    write(projects / "p" / "a.jsonl", [rec("user", "keeper guava")])
    chats.update_index(projects, days=90, now=NOW)
    chats.update_index(tmp_path / "nowhere", days=90, now=NOW)
    assert texts("guava")


def test_short_cjk_terms(projects):
    write(projects / "p" / "a.jsonl", [rec("user", "来期の予算について相談"),
                                        rec("user", "会議は明日")])
    chats.update_index(projects, days=90, now=NOW)
    assert texts("予算") == ["来期の予算について相談"]
    assert texts("会議") == ["会議は明日"]
    assert texts("予算 相談") == ["来期の予算について相談"]
    assert chats.search("金") == []  # one character is too little


def test_update_skipped_while_another_indexer_runs(projects, ears_home):
    import fcntl
    write(projects / "p" / "a.jsonl", [rec("user", "locked lemon")])
    with open(ears_home / "chats.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert chats.update_index(projects, days=90, now=NOW) == chats.SKIPPED
    assert chats.update_index(projects, days=90, now=NOW) == 1


def test_excluded_projects_not_indexed_purged_and_restored(projects):
    write(projects / "-Users-x-client-a" / "a.jsonl",
          [rec("user", "confidential quince", cwd="/Users/x/client-a")])
    write(projects / "-Users-x-hobby" / "b.jsonl", [rec("user", "public quince", cwd="/Users/x/hobby")])
    chats.update_index(projects, days=90, now=NOW)
    assert len(chats.search("quince")) == 2
    chats.update_index(projects, days=90, now=NOW, exclude=["client-a"])
    assert texts("quince") == ["public quince"]
    assert not any("confidential" in r for r in rows())  # purged, not just hidden
    assert texts("quince", exclude=["hobby"]) == []  # search filters too
    chats.update_index(projects, days=90, now=NOW, exclude=[])
    assert len(chats.search("quince")) == 2


def test_tool_call_retries_index_when_skipped(indexed, monkeypatch):
    results = iter([chats.SKIPPED, 0, 0])
    calls = []

    def fake(*a, **kw):
        calls.append(1)
        return next(results)

    monkeypatch.setattr(chats, "update_index", fake)
    srv, out = server(clock=lambda: 1000.0)
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "search_past_chats", "arguments": {"query": "yankee"}}}
    srv.handle(msg)
    srv.handle(msg)  # the first update was skipped: try again
    srv.handle(msg)  # the second one ran: no update within a minute
    assert len(calls) == 2


def test_tool_respects_exclude_config(indexed, ears_home):
    (ears_home / "config.toml").write_text('past_chats_exclude = ["shop-app"]\n')
    srv, out = server()
    srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "search_past_chats", "arguments": {"query": "yankee"}}})
    (resp,) = sent(out)
    assert resp["result"]["content"][0]["text"] == chats.NO_HITS


def test_config_past_chats_exclude(ears_home):
    from ears import config

    assert config.load().past_chats_exclude == []
    (ears_home / "config.toml").write_text('past_chats_exclude = "x"\n')
    assert config.load().past_chats_exclude == []
    assert "past_chats_exclude" in config.last_warning()


# --- fix round 2 (re-review R-I3) ----------------------------------------------------------


@pytest.mark.parametrize("text", [
    "a" * 40_000 + " " + "x_" * 20_000,
    "x_" * 40_000,
    "A" * 80_000,
    "token" * 16_000,
])
def test_redaction_is_fast_on_pathological_input(text):
    t = time.monotonic()
    chats.redact(text)
    assert time.monotonic() - t < 0.2


def test_long_message_is_cut_before_redaction():
    obj = rec("user", "start " + "x_" * 100_000 + " api_key=hunter2hunter2")
    t = time.monotonic()
    role, text = chats._message(obj)
    assert time.monotonic() - t < 0.2 and len(text) <= chats.MAX_TEXT
