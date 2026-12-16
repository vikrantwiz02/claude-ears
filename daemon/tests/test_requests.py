"""Requests from the ears app into the meeting window: requests.jsonl -> channel events."""

import io
import json
import os
import re

import pytest

from ears import answers, channel, events, requests, state
from ears.events import Line

T0 = 1_000_000.0
MEETING = ('/opt/homebrew/bin/claude --dangerously-load-development-channels plugin:ears@ears '
           '--permission-mode manual')


@pytest.fixture(autouse=True)
def as_meeting_window(monkeypatch):
    monkeypatch.setattr(channel, "_ancestor_args", lambda: [MEETING])


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def now(self):
        return self.t


@pytest.fixture
def sess(ears_home):
    s = ears_home / "sessions" / "a"
    s.mkdir(parents=True)
    state.write(state.State(pid=os.getpid(), session=str(s), started_at=T0))
    return s


def add(session, lid, text, speaker="Others-1", start=20.0, lang="en"):
    events.append(session, Line(id=lid, rev=0, start=start, end=start + 1, speaker=speaker,
                                lang=lang, text=text, status="live", provider="elevenlabs"))


class Rig:
    def __init__(self):
        self.clock = Clock()
        self.events: list[dict] = []
        self.w = channel.Watcher(self.events.append, clock=self.clock.now)

    def tick(self, dt=0.0):
        self.clock.t += dt
        self.w.tick()

    def settle(self, seconds=3.0):
        for _ in range(int(seconds / 0.3) + 1):
            self.tick(0.3)


# --- the requests file --------------------------------------------------------------------


def test_add_ask_writes_a_row_and_returns_its_eid(ears_home):
    eid = requests.add_ask("Recap the last 5 minutes", now=T0)
    assert answers.EID.fullmatch(eid)
    (row,) = [json.loads(r) for r in (ears_home / requests.REQUESTS_FILE).read_text().splitlines()]
    assert row == {"eid": eid, "ts": T0, "kind": "ask", "text": "Recap the last 5 minutes"}


@pytest.mark.parametrize("text", ["", "   ", "x" * (requests.TEXT_MAX + 1), 5, None])
def test_add_ask_refuses_bad_text(ears_home, text):
    with pytest.raises(ValueError):
        requests.add_ask(text, now=T0)


def test_add_ask_flattens_control_characters(ears_home):
    eid = requests.add_ask("line one\nline\ttwo\x00", now=T0)
    (row,) = requests.read_new(0)[0]
    assert row["eid"] == eid and row["text"] == "line one line two"


@pytest.mark.parametrize("of,want", [("zz", "detail"), ("a" * 16, "louder"), ("a" * 16, None)])
def test_add_variant_validates(ears_home, of, want):
    with pytest.raises(ValueError):
        requests.add_variant(of, want, now=T0)


def test_read_new_skips_garbage_and_waits_for_partial_rows(ears_home):
    path = ears_home / requests.REQUESTS_FILE
    path.write_text('{"bad json\n[1]\n{"eid": "x", "kind": "ask", "text": "t", "ts": 1}\n')
    rows, off = requests.read_new(0)
    assert rows == []
    with open(path, "a") as f:
        f.write('{"eid": "' + "b" * 16 + '", "kind": "ask", "text": "hi", "ts": 2')
    rows, off2 = requests.read_new(off)
    assert rows == [] and off2 == off
    with open(path, "a") as f:
        f.write("}\n")
    rows, _ = requests.read_new(off2)
    assert [r["text"] for r in rows] == ["hi"]


# --- the channel ----------------------------------------------------------------------------


def test_ask_goes_out_with_its_eid_and_recent_meeting_lines(sess):
    add(sess, "s-1", "Epic 08 fixes landed in staging.", start=10.0)
    add(sess, "m-1", "I'll open the PR today.", speaker="You", start=15.0)
    r = Rig()
    r.tick()
    eid = requests.add_ask("Recap the last 5 minutes", now=r.clock.t)
    r.settle()
    (ev,) = r.events
    m = ev["meta"]
    assert m["kind"] == "ask" and m["eid"] == eid
    assert all(re.fullmatch(r"[A-Za-z0-9_]+", k) and isinstance(v, str) for k, v in m.items())
    c = ev["content"]
    assert channel.ASK_HEADER in c and "Recap the last 5 minutes" in c
    assert "Epic 08 fixes landed in staging." in c and "I'll open the PR today." in c
    (logged,) = answers.read_events(sess)
    assert logged["eid"] == eid and logged["kind"] == "ask"
    assert logged["text"] == "Recap the last 5 minutes"


def test_requests_written_before_the_channel_attached_are_not_replayed(sess):
    requests.add_ask("old question", now=T0 - 1)
    r = Rig()
    r.settle()
    assert r.events == []


def dropped(sess):
    return {e["eid"]: e["dropped"] for e in answers.read_events(sess) if e.get("dropped")}


def test_stale_requests_are_dropped(sess):
    r = Rig()
    r.tick()
    eid = requests.add_ask("from long ago", now=r.clock.t - requests.MAX_AGE - 1)
    r.settle()
    assert r.events == []
    assert dropped(sess) == {eid: requests.DROP_STALE}  # review I1: the app hears of it
    (rec,) = answers.read_events(sess)
    assert rec["kind"] == "ask" and rec["text"] == "from long ago"


def test_requests_only_while_recording(sess):
    state.update(lambda s: setattr(s, "stopped_at", T0) or s)
    r = Rig()
    r.tick()
    eid = requests.add_ask("anyone?", now=r.clock.t)
    r.settle()
    assert r.events == []
    assert dropped(sess) == {eid: requests.DROP_STOPPED}
    assert requests.DROP_STOPPED == "Not sent: the recording has stopped."


def test_asks_go_out_even_with_live_answers_off(sess):
    state.update(lambda s: setattr(s, "live", False) or s)
    r = Rig()
    r.tick()
    requests.add_ask("What did I agree to in this meeting?", now=r.clock.t)
    r.settle()
    assert len(r.events) == 1


def test_duplicates_are_sent_once(sess):
    r = Rig()
    r.tick()
    eid = requests.add_ask("Recap the last 5 minutes", now=r.clock.t)
    # the same row twice (a retried write), and the same text again moments later
    row = (sess.parent.parent / requests.REQUESTS_FILE).read_text()
    with open(sess.parent.parent / requests.REQUESTS_FILE, "a") as f:
        f.write(row)
    again = requests.add_ask("Recap the last 5 minutes", now=r.clock.t)
    r.settle(6)
    assert [e["meta"]["eid"] for e in r.events] == [eid]
    assert dropped(sess) == {again: requests.DROP_REPEAT}
    assert requests.DROP_REPEAT == "Not sent: the same question was asked a few seconds ago."


def test_requests_are_bounded_and_spaced(sess):
    r = Rig()
    r.tick()
    eids = [requests.add_ask(f"question number {i}", now=r.clock.t)
            for i in range(requests.QUEUE_MAX + 4)]
    r.tick(0.3)
    assert len(r.events) == 1  # one at a time
    r.settle(20)
    assert len(r.events) == requests.QUEUE_MAX + 1  # the one sent at once, plus the queue
    texts = [e["content"] for e in r.events]
    assert any("question number 0" in t for t in texts)  # the first goes out at once
    assert any(f"question number {requests.QUEUE_MAX + 3}" in t for t in texts)  # newest kept
    sent = {e["meta"]["eid"] for e in r.events}
    assert dropped(sess) == {e: requests.DROP_BUSY for e in eids if e not in sent}


def test_variant_names_the_earlier_answer_and_the_wanted_form(sess):
    orig = "a1b2c3d4e5f60718"
    answers.log_event(sess, {"eid": orig, "ts": T0, "kind": "question", "speaker": "Others-1",
                             "t": 20.0, "at": "00:00:20", "lang": "en",
                             "questions": [{"id": "s-1", "speaker": "Others-1", "t": 20.0,
                                            "at": "00:00:20", "lang": "en",
                                            "text": "When is the GA release?"}]})
    with open(sess / answers.ANSWERS_FILE, "a") as f:
        f.write(json.dumps({"eid": orig, "rev": 0, "status": "ok", "say": "On 20 January."}) + "\n")
    r = Rig()
    r.tick()
    eid = requests.add_variant(orig, "ja", now=r.clock.t)
    r.settle()
    (ev,) = r.events
    m = ev["meta"]
    assert m["kind"] == "variant" and m["eid"] == eid and m["of"] == orig and m["want"] == "ja"
    assert "When is the GA release?" in ev["content"] and "On 20 January." in ev["content"]
    assert "Japanese" in ev["content"]
    logged = answers.read_events(sess)[-1]
    assert logged["variant_of"] == orig and logged["want"] == "ja"
    assert logged["questions"][0]["text"] == "When is the GA release?"


def test_variant_of_an_unknown_eid_is_dropped(sess):
    r = Rig()
    r.tick()
    eid = requests.add_variant("f" * 16, "shorter", now=r.clock.t)
    r.settle()
    assert r.events == []
    assert dropped(sess) == {eid: requests.DROP_UNKNOWN}
    rec = answers.read_events(sess)[-1]
    assert rec["kind"] == "variant" and rec["variant_of"] == "f" * 16 and rec["want"] == "shorter"


def test_meeting_questions_and_asks_both_go_out(sess):
    r = Rig()
    r.tick()
    add(sess, "s-1", "What is the capital of Japan?")
    requests.add_ask("What does E2E mean here?", now=r.clock.t)
    r.settle(8)
    kinds = sorted(e["meta"]["kind"] for e in r.events)
    assert kinds == ["ask", "question"]


def test_instructions_cover_asks_and_variants_and_keep_the_never_list():
    text = channel.INSTRUCTIONS
    for phrase in ('kind="ask"', 'kind="variant"', "ears app", "NEVER list still applies"):
        assert phrase in text, phrase


def test_server_pushes_ask_events_on_stdout(sess):
    out = io.BytesIO()
    srv = channel.Server(io.BytesIO(), out, clock=Clock().now, run_watcher=False)
    srv.watcher.tick()
    requests.add_ask("Recap the last 5 minutes", now=srv.watcher.clock())
    srv.watcher.tick()
    msgs = [json.loads(l) for l in out.getvalue().decode().splitlines()]
    assert msgs and msgs[0]["params"]["meta"]["kind"] == "ask"
