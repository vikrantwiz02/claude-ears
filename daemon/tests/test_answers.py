"""Answer capture: the meeting window's replies, read from its session transcript."""

import json
import os
from pathlib import Path

import pytest

from ears import answers

E1 = "a1b2c3d4e5f60718"
E2 = "0f1e2d3c4b5a6978"
E3 = "1234567890abcdef"
T0 = 1_000_000.0


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def now(self):
        return self.t


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


class Rig:
    def __init__(self, tmp_path: Path):
        self.session = tmp_path / "sessions" / "a"
        self.session.mkdir(parents=True)
        self.projects = tmp_path / "projects"
        self.window = self.projects / "-Users-me-Documents-app"
        self.window.mkdir(parents=True)
        self.clock = Clock()
        self.tailer = answers.Tailer(self.session, self.projects, clock=self.clock.now)

    def event(self, eid, kind="question", text="When is the GA release?", **extra):
        rec = {"eid": eid, "ts": self.clock.t, "kind": kind, "speaker": "Others-1",
               "at": "00:08:40", "t": 520.0, "lang": "en",
               "questions": [{"id": "s-1", "speaker": "Others-1", "t": 520.0,
                              "lang": "en", "text": text}], **extra}
        answers.log_event(self.session, rec)
        return rec

    def poll(self, dt=0.0):
        self.clock.t += dt
        return self.tailer.poll()

    def saved(self):
        return answers.read_answers(self.session)


def channel_record(eid, kind="question", origin=True, sid="sess-1"):
    content = (f'<channel source="plugin:ears:ears" speaker="Others-1" at="00:08:40" '
               f'lang="en" kind="{kind}" count="1" eid="{eid}">\nAsked in the meeting:\n'
               f'[00:08:40] Others-1 (en): When is the GA release?\n</channel>')
    rec = {"type": "user", "sessionId": sid, "message": {"role": "user", "content": content}}
    if origin:
        rec["origin"] = {"kind": "channel", "server": "plugin:ears:ears"}
    return rec


def assistant(*blocks, mid="m1"):
    content = []
    for b in blocks:
        content.append({"type": "text", "text": b} if isinstance(b, str) else b)
    return {"type": "assistant", "message": {"id": mid, "role": "assistant", "content": content}}


def tool_use():
    return assistant({"type": "tool_use", "id": "t1", "name": "Grep", "input": {"pattern": "GA"}})


def tool_result():
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "release.md: GA on 20 Jan"}]}}


def owner(text="thanks"):
    return {"type": "user", "message": {"role": "user", "content": text}}


def block(eid, say="GA is on 20 January.", confidence="high", sources=None, skip=False):
    sources = sources if sources is not None else [
        {"kind": "repo", "label": "repo release.md", "detail": "Lists GA on 20 Jan."}]
    return ("<ears-answer>" + json.dumps({"eid": eid, "say": say, "confidence": confidence,
                                          "sources": sources, "skip": skip}, ensure_ascii=False)
            + "</ears-answer>")


def write(path: Path, *records, raw: str | None = None):
    with open(path, "a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        if raw is not None:
            f.write(raw)


REPLY = ("💬 GA is on 20 January.\n— from: repo release.md\n\n" + block(E1))


# --- block parsing --------------------------------------------------------------------


def test_parse_block_reads_the_schema():
    (b,) = answers.parse_blocks("💬 hi\n" + block(E1))
    assert b == {"eid": E1, "say": "GA is on 20 January.", "confidence": "high",
                 "sources": [{"kind": "repo", "label": "repo release.md",
                              "detail": "Lists GA on 20 Jan."}], "skip": False}


@pytest.mark.parametrize("raw", [
    "<ears-answer>{not json}</ears-answer>",
    "<ears-answer>[1, 2]</ears-answer>",
    '<ears-answer>{"eid": "x", "confidence": "high"}</ears-answer>',  # no say, no skip
    '<ears-answer>{"say": "unterminated"',
    "no block at all",
])
def test_malformed_blocks_are_ignored(raw):
    assert answers.parse_blocks(raw) == []


def test_block_values_are_normalised():
    raw = ("```\n<ears-answer>" + json.dumps({
        "eid": "NOT-AN-EID", "say": "💬 line one\n💬 line two", "confidence": "Certain",
        "sources": [{"kind": "repo", "label": "a", "detail": "b"}, {"kind": "website", "label": "x"},
                    "junk", {"kind": "chat", "label": 5}, {"kind": "chat", "label": "c" * 500}],
        "skip": "yes"}) + "</ears-answer>\n```")
    (b,) = answers.parse_blocks(raw)
    assert b["eid"] is None
    assert b["say"] == "line one\nline two"
    assert b["confidence"] == "unsure"
    assert b["skip"] is False
    assert [s["kind"] for s in b["sources"]] == ["repo", "chat"]
    assert len(b["sources"][1]["label"]) <= answers.LABEL_MAX
    assert b["sources"][0] == {"kind": "repo", "label": "a", "detail": "b"}


def test_skip_block_needs_no_say():
    (b,) = answers.parse_blocks(block(E1, say="", skip=True, sources=[]))
    assert b["skip"] is True and b["say"] == ""


@pytest.mark.parametrize("text,say,skip", [
    ("Let me check.\n💬 GA is on 20 January.\n💬 I'll confirm.\n— from: repo", "GA is on 20 January.", False),
    ("💬 (skip)", "", True),
    ("GA is on 20 January.\n— from: general knowledge", "GA is on 20 January.", False),
    ("", "", None),
])
def test_fallback_takes_the_first_answer_line(text, say, skip):
    got = answers.fallback(text)
    if skip is None:
        assert got is None
    else:
        assert got["say"] == say and got["skip"] is skip
        assert got["confidence"] == "unsure" and got["sources"] == []


# --- the tailer -----------------------------------------------------------------------


def test_reply_with_block_is_captured(rig):
    rig.event(E1)
    f = rig.window / "sess-1.jsonl"
    write(f, channel_record(E1), assistant("💬 GA is on 20 January.\n— from: repo release.md"),
          assistant(block(E1)))
    (got,) = rig.poll(1)
    assert got["eid"] == E1 and got["status"] == "ok" and got["rev"] == 0
    assert got["say"] == "GA is on 20 January." and got["confidence"] == "high"
    assert got["event"]["questions"][0]["text"] == "When is the GA release?"
    assert rig.saved()[E1]["say"] == "GA is on 20 January."
    assert rig.poll(1) == []  # never twice


def test_tool_calls_in_between_are_skipped(rig):
    rig.event(E1)
    f = rig.window / "sess-1.jsonl"
    write(f, channel_record(E1), assistant({"type": "thinking", "thinking": "hmm"}), tool_use(),
          tool_result(), assistant(REPLY))
    (got,) = rig.poll(1)
    assert got["status"] == "ok" and got["sources"][0]["kind"] == "repo"


def test_record_without_origin_is_still_an_ears_event(rig):
    rig.event(E1)
    write(rig.window / "s.jsonl", channel_record(E1, origin=False), assistant(REPLY))
    assert rig.poll(1)[0]["status"] == "ok"


def test_late_reply_is_picked_up_when_it_arrives(rig):
    rig.event(E1)
    f = rig.window / "sess-1.jsonl"
    write(f, channel_record(E1))
    assert rig.poll(1) == []
    write(f, tool_use())
    assert rig.poll(5) == []
    write(f, tool_result(), assistant(REPLY))
    (got,) = rig.poll(1)
    assert got["status"] == "ok"


def test_partial_last_line_waits_for_the_rest(rig):
    rig.event(E1)
    f = rig.window / "sess-1.jsonl"
    line = json.dumps(assistant(REPLY))
    write(f, channel_record(E1), raw=line[:40])
    assert rig.poll(1) == []
    write(f, raw=line[40:] + "\n")
    assert rig.poll(1)[0]["status"] == "ok"


def test_missing_block_falls_back_to_the_first_answer_line_once_settled(rig):
    rig.event(E1)
    f = rig.window / "sess-1.jsonl"
    write(f, channel_record(E1), assistant("💬 Probably in January.\n— from: general knowledge"))
    assert rig.poll(1) == []  # may still be writing
    (got,) = rig.poll(answers.SETTLE)
    assert got["status"] == "fallback" and got["say"] == "Probably in January."
    assert got["confidence"] == "unsure" and got["sources"] == []


def test_next_turn_ends_a_reply_without_a_block(rig):
    rig.event(E1)
    rig.event(E2)
    f = rig.window / "sess-1.jsonl"
    write(f, channel_record(E1), assistant("💬 Probably in January."),
          channel_record(E2), assistant(block(E2, say="Yes.")))
    got = {r["eid"]: r for r in rig.poll(1)}
    assert got[E1]["status"] == "fallback" and got[E1]["say"] == "Probably in January."
    assert got[E2]["status"] == "ok" and got[E2]["say"] == "Yes."


def test_owner_typing_ends_the_turn(rig):
    rig.event(E1)
    f = rig.window / "sess-1.jsonl"
    write(f, channel_record(E1), assistant("💬 Probably."), owner("what about Feb?"))
    (got,) = rig.poll(1)
    assert got["status"] == "fallback" and got["say"] == "Probably."


def test_block_for_a_known_eid_after_the_owner_typed_still_counts(rig):
    # review C1: a block naming a known event goes to that event, whatever the turn
    rig.event(E1)
    f = rig.window / "sess-1.jsonl"
    write(f, channel_record(E1), assistant("💬 Probably."), owner("what about Feb?"),
          assistant(block(E1, say="from the owner's turn")))
    rig.poll(1)
    assert rig.saved()[E1]["status"] == "ok" and rig.saved()[E1]["say"] == "from the owner's turn"


def test_malformed_block_falls_back(rig):
    rig.event(E1)
    write(rig.window / "s.jsonl", channel_record(E1),
          assistant("💬 GA is in January.\n<ears-answer>{oops}</ears-answer>"), owner())
    (got,) = rig.poll(1)
    assert got["status"] == "fallback" and got["say"] == "GA is in January."


def test_late_block_upgrades_a_fallback(rig):
    rig.event(E1)
    f = rig.window / "s.jsonl"
    write(f, channel_record(E1), assistant("💬 GA is on 20 January."))
    assert rig.poll(1) == []
    (first,) = rig.poll(answers.SETTLE)
    assert first["status"] == "fallback"
    write(f, assistant(block(E1)))
    (second,) = rig.poll(1)
    assert second["status"] == "ok" and second["rev"] == 1
    assert rig.saved()[E1]["status"] == "ok"


def test_skip_is_recorded(rig):
    rig.event(E1)
    write(rig.window / "s.jsonl", channel_record(E1),
          assistant("💬 (skip)\n" + block(E1, say="", skip=True, sources=[])))
    (got,) = rig.poll(1)
    assert got["skip"] is True and got["status"] == "ok"


def test_no_reply_is_marked_missing_after_a_while(rig):
    rig.event(E1)
    write(rig.window / "s.jsonl", channel_record(E1))
    assert rig.poll(answers.SETTLE + 1) == []
    (got,) = rig.poll(answers.GIVE_UP)
    assert got["status"] == "missing" and got["say"] == ""


def test_event_no_window_received_is_marked_missing(rig):
    rig.event(E1)
    (got,) = rig.poll(answers.GIVE_UP + 1)
    assert got["status"] == "missing"


def test_missing_is_upgraded_by_a_very_late_reply(rig):
    rig.event(E1)
    f = rig.window / "s.jsonl"
    write(f, channel_record(E1))
    assert rig.poll(answers.GIVE_UP + 1)[0]["status"] == "missing"
    write(f, assistant(REPLY))
    (got,) = rig.poll(1)
    assert got["status"] == "ok" and got["rev"] == 1


def test_two_events_before_one_reply_share_it(rig):
    rig.event(E1)
    rig.event(E2, text="And the beta?")
    write(rig.window / "s.jsonl", channel_record(E1), channel_record(E2),
          assistant("💬 GA is on 20 January.\n" + block(E2, say="GA is on 20 January.")))
    got = {r["eid"]: r for r in rig.poll(1)}
    assert got[E2]["status"] == "ok" and "shared_with" not in got[E2]
    assert E1 not in got  # the turn may still bring E1's own block
    got = {r["eid"]: r for r in rig.poll(answers.SETTLE)}
    assert got[E1]["say"] == "GA is on 20 January." and got[E1]["shared_with"] == E2
    assert got[E1]["status"] == "ok"


def test_two_blocks_in_one_reply_each_go_to_their_event(rig):
    rig.event(E1)
    rig.event(E2)
    write(rig.window / "s.jsonl", channel_record(E1), channel_record(E2),
          assistant(block(E1, say="one") + "\n" + block(E2, say="two")))
    got = {r["eid"]: r for r in rig.poll(1)}
    assert got[E1]["say"] == "one" and got[E2]["say"] == "two"


def test_multiple_windows_each_answer_their_own_event(rig):
    other = rig.projects / "-Users-me-Documents-other"
    other.mkdir()
    rig.event(E1)
    rig.event(E2)
    write(rig.window / "a.jsonl", channel_record(E1), assistant(block(E1, say="from a")))
    write(other / "b.jsonl", channel_record(E2, sid="b"), assistant(block(E2, say="from b")))
    got = {r["eid"]: r["say"] for r in rig.poll(1)}
    assert got == {E1: "from a", E2: "from b"}


def test_resumed_session_copy_is_not_recorded_twice(rig):
    rig.event(E1)
    rig.event(E2)
    write(rig.window / "first.jsonl", channel_record(E1), assistant(REPLY))
    assert len(rig.poll(1)) == 1
    # `claude --resume` starts a new file that repeats the earlier turns, then goes on
    write(rig.window / "second.jsonl", channel_record(E1, sid="second"), assistant(REPLY),
          channel_record(E2, sid="second"), assistant(block(E2, say="new")))
    got = rig.poll(answers.DISCOVER_EVERY)
    assert [(r["eid"], r["say"]) for r in got] == [(E2, "new")]


def test_unknown_eids_and_other_chats_are_ignored(rig):
    rig.event(E1)
    write(rig.window / "owner-chat.jsonl", owner(f'look at eid="{E1}" in this code'),
          assistant(block(E1, say="discussing code, not answering")))
    write(rig.window / "window.jsonl", channel_record(E3), assistant(block(E3, say="not ours")))
    assert rig.poll(1) == []


def test_restart_does_not_rewrite_saved_answers(rig):
    rig.event(E1)
    write(rig.window / "s.jsonl", channel_record(E1), assistant(REPLY))
    assert len(rig.poll(1)) == 1
    again = answers.Tailer(rig.session, rig.projects, clock=rig.clock.now)
    assert again.poll() == []


def test_files_untouched_since_the_events_are_never_read(rig):
    old = rig.window / "old.jsonl"
    write(old, owner("x"))
    os.utime(old, (T0 - 3600, T0 - 3600))
    rig.event(E1)
    rig.poll(1)
    assert str(old) not in rig.tailer.files


def test_answers_file_reader_takes_the_latest_rev(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    with open(s / answers.ANSWERS_FILE, "w") as f:
        f.write(json.dumps({"eid": E1, "rev": 0, "status": "fallback", "say": "a"}) + "\n")
        f.write("garbage\n")
        f.write(json.dumps({"eid": E1, "rev": 1, "status": "ok", "say": "b"}) + "\n")
    assert answers.read_answers(s)[E1]["say"] == "b"


def test_event_log_round_trip(tmp_path):
    s = tmp_path / "s"
    s.mkdir()
    answers.log_event(s, {"eid": E1, "kind": "question"})
    with (s / answers.EVENTS_FILE).open("a") as f:
        f.write("{bad\n")
    answers.log_event(s, {"eid": E2, "kind": "ask", "text": "recap"})
    assert [e["eid"] for e in answers.read_events(s)] == [E1, E2]


def test_new_eid_shape():
    a, b = answers.new_eid(), answers.new_eid()
    assert a != b and answers.EID.fullmatch(a)


# --- fix round 1: routing by eid, turn ends, discovery ---------------------------------------


def test_event_pushed_mid_turn_after_a_tool_result(rig):
    # review C1 reproduction: E2 lands in the transcript at a tool boundary of E1's reply
    rig.event(E1)
    rig.event(E2, text="And the beta?")
    f = rig.window / "s.jsonl"
    write(f, channel_record(E1), assistant("Let me check the release doc."), tool_use(),
          tool_result(), channel_record(E2),
          assistant("💬 GA is on 20 Jan.\n" + block(E1, say="GA is on 20 Jan.")))
    got = {r["eid"]: r for r in rig.poll(1)}
    assert got[E1]["status"] == "ok" and got[E1]["say"] == "GA is on 20 Jan."
    assert E2 not in got
    write(f, assistant("💬 Beta is in March.\n" + block(E2, say="Beta is in March.")))
    got = {r["eid"]: r for r in rig.poll(1)}
    assert got[E2]["status"] == "ok" and got[E2]["say"] == "Beta is in March."
    assert rig.saved()[E1]["say"] == "GA is on 20 Jan."


def test_event_pushed_mid_turn_without_its_own_block_does_not_take_the_other_answer(rig):
    rig.event(E1)
    rig.event(E2, text="And the beta?")
    f = rig.window / "s.jsonl"
    write(f, channel_record(E1), assistant("Let me check."), tool_use(), tool_result(),
          channel_record(E2), assistant("💬 GA is on 20 Jan.\n" + block(E1, say="GA is on 20 Jan.")),
          assistant("💬 Beta is in March."))
    rig.poll(1)
    rig.poll(answers.SETTLE)
    saved = rig.saved()
    assert saved[E1]["say"] == "GA is on 20 Jan."
    assert saved[E2]["status"] == "fallback" and saved[E2]["say"] == "Beta is in March."


def test_spare_block_goes_to_the_event_still_without_one(rig):
    rig.event(E1)
    rig.event(E2)
    write(rig.window / "s.jsonl", channel_record(E1), channel_record(E2),
          assistant(block(E2, say="two") + "\n" + '<ears-answer>{"say": "one"}</ears-answer>'))
    got = {r["eid"]: r["say"] for r in rig.poll(1)}
    assert got == {E2: "two", E1: "one"}


def channel_record_many(*eids, split=True):
    tags = [(f'<channel source="plugin:ears:ears" kind="question" count="1" eid="{e}">\n'
             f'Asked in the meeting:\n[00:08:40] Others-1 (en): q {i}?\n</channel>')
            for i, e in enumerate(eids)]
    content = [{"type": "text", "text": t} for t in tags] if split else "\n".join(tags)
    return {"type": "user", "message": {"role": "user", "content": content},
            "origin": {"kind": "channel", "server": "plugin:ears:ears"}}


@pytest.mark.parametrize("split", [True, False])
def test_every_channel_tag_in_one_user_record_is_read(rig, split):
    # review I2: two queued notifications delivered as one user record
    rig.event(E1)
    rig.event(E2)
    write(rig.window / "s.jsonl", channel_record_many(E1, E2, split=split),
          assistant(block(E1, say="one") + "\n" + block(E2, say="two")))
    got = {r["eid"]: r["say"] for r in rig.poll(1)}
    assert got == {E1: "one", E2: "two"}


def test_half_written_channel_record_is_read_again_by_discovery(rig):
    # review I3: discovery must not skip past a row it caught half-written
    rig.event(E1)
    f = rig.window / "s.jsonl"
    row = json.dumps(channel_record(E1))
    cut = row.index(E1) + len(E1) + 10  # the eid is there, the row is not complete
    write(f, owner("earlier"), raw=row[:cut])
    assert rig.poll(1) == []
    write(f, raw=row[cut:] + "\n")
    write(f, assistant(REPLY))
    got = []
    for _ in range(3):
        got += rig.poll(answers.DISCOVER_EVERY)
    assert [(r["eid"], r["status"]) for r in got] == [(E1, "ok")]


def test_no_fallback_while_a_tool_call_is_still_running(rig):
    # review I5: "Let me check GitHub." is not the answer while gh is still running
    rig.event(E1)
    f = rig.window / "s.jsonl"
    write(f, channel_record(E1), assistant("💬 Let me check GitHub."), tool_use())
    assert rig.poll(1) == []
    assert rig.poll(answers.SETTLE + 30) == []
    write(f, tool_result())
    assert rig.poll(answers.SETTLE + 1) == []  # a tool result: the reply goes on
    write(f, assistant("💬 PR 12 is still open."))
    assert rig.poll(1) == []
    (got,) = rig.poll(answers.SETTLE)
    assert got["status"] == "fallback" and got["say"] == "PR 12 is still open."


def test_discovery_stops_once_the_window_is_known(rig):
    # review M2: an event whose window is known is not searched for again
    rig.event(E1)
    write(rig.window / "s.jsonl", channel_record(E1), assistant("💬 Probably."))
    rig.poll(1)
    other = rig.window / "later.jsonl"
    write(other, owner("x"))
    rig.poll(answers.SETTLE)
    rig.poll(answers.DISCOVER_EVERY)
    assert str(other) not in rig.tailer.files


def test_a_dropped_request_is_recorded_with_its_reason(rig):
    # review I1: an ask the channel did not send resolves at once, with a plain reason
    answers.log_event(rig.session, {"eid": E1, "ts": rig.clock.t, "kind": "ask", "text": "recap",
                                    "dropped": "Not sent: the recording has stopped."})
    (got,) = rig.poll(1)
    assert got["status"] == "dropped" and got["say"] == "Not sent: the recording has stopped."
    assert rig.poll(answers.GIVE_UP + 1) == []  # never turned into "missing"


def test_a_request_another_window_did_send_replaces_the_drop(rig):
    answers.log_event(rig.session, {"eid": E1, "ts": rig.clock.t, "kind": "ask", "text": "recap",
                                    "dropped": "Not sent: the same question was asked a few seconds ago."})
    rig.poll(1)
    rig.event(E1, kind="ask")
    write(rig.window / "s.jsonl", channel_record(E1, kind="ask"),
          assistant(block(E1, say="Here is the recap.")))
    got = rig.poll(answers.DISCOVER_EVERY)
    assert [(r["eid"], r["status"], r["say"]) for r in got] == [(E1, "ok", "Here is the recap.")]
    assert rig.tailer.events[E1].get("dropped") is None
