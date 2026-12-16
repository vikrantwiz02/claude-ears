from ears import events, transcript
from ears.events import Line


def test_latest_keeps_highest_rev_sorted(tmp_path):
    events.append(tmp_path, Line("sys-1", 0, 5.0, 6.0, "Others", "hi", "मैं कल", "live", "x"))
    events.append(tmp_path, Line("mic-1", 0, 1.0, 2.0, "You", "en", "hello", "live", "x"))
    events.append(tmp_path, Line("sys-1", 1, 5.0, 6.0, "Others", "hi", "main kal", "final", "x"))
    assert [(l.id, l.text) for l in events.latest(tmp_path)] == [("mic-1", "hello"), ("sys-1", "main kal")]


def test_latest_skips_bad_json(tmp_path):
    (tmp_path / "live.jsonl").write_text("{bad\n")
    assert events.latest(tmp_path) == []


def test_latest_missing_file_and_bad_shape(tmp_path):
    assert events.latest(tmp_path) == []
    (tmp_path / "live.jsonl").write_text('{"id": "a"}\n[1]\n')
    assert events.latest(tmp_path) == []


def test_latest_ties_sorted_by_id(tmp_path):
    events.append(tmp_path, Line("sys-1", 0, 1.0, 2.0, "Others", "en", "b", "live", "x"))
    events.append(tmp_path, Line("mic-1", 0, 1.0, 2.0, "You", "en", "a", "live", "x"))
    assert [l.id for l in events.latest(tmp_path)] == ["mic-1", "sys-1"]


def test_append_utf8_not_escaped(tmp_path):
    events.append(tmp_path, Line("m", 0, 0, 1, "You", "ja", "日本語", "live", "x"))
    assert "日本語" in (tmp_path / "live.jsonl").read_bytes().decode("utf-8")


def test_render_format():
    l = Line("sys-2", 0, 751.0, 753.0, "Others-2", "ja", "来週の金曜日までにお願いします", "final", "x")
    assert transcript.render([l]) == "[00:12:31] Others-2 (ja): 来週の金曜日までにお願いします\n"


def test_render_marks_status():
    assert transcript.render([Line("m", 0, 0, 1, "You", "hi", "x", "uncorrected", "x")]).rstrip().endswith("(uncorrected)")
    assert "⏳ pending" in transcript.render([Line("m", 0, 0, 1, "You", "?", "", "pending", "x")])


def test_write_atomic(tmp_path):
    events.append(tmp_path, Line("m", 0, 3725.9, 3727, "You", "en", "hi", "final", "x"))
    transcript.write(tmp_path)
    assert (tmp_path / "transcript.md").read_text(encoding="utf-8") == "[01:02:05] You (en): hi\n"
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_latest_keeps_lines_with_unicode_separators(tmp_path):
    texts = ["a\u2028b", "a\u2029b", "a\x0cb", "a\x85b", "a\x0bb", "a\x1cb"]
    for i, t in enumerate(texts):
        events.append(tmp_path, Line(f"m-{i}", 0, float(i), i + 1.0, "You", "en", t, "live", "x"))
    assert [l.text for l in events.latest(tmp_path)] == texts


def test_write_uses_unique_temp_names(tmp_path, monkeypatch):
    import os

    events.append(tmp_path, Line("m", 0, 0, 1, "You", "en", "hi", "final", "x"))
    seen = []
    real = os.replace

    def spy(src, dst):
        seen.append(os.path.basename(src))
        real(src, dst)

    monkeypatch.setattr(transcript.os, "replace", spy)
    transcript.write(tmp_path)
    transcript.write(tmp_path)
    assert len(set(seen)) == 2 and all(str(os.getpid()) in n for n in seen)
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_render_skips_lines_with_no_text():
    lines = [
        Line("m-1", 1, 0, 1, "You", "und", "", "final", "whisper_local"),
        Line("m-2", 0, 2, 3, "You", "en", "hi", "live", "x"),
        Line("m-3", 0, 4, 5, "You", "und", "", "pending", "ears"),
    ]
    assert transcript.render(lines) == (
        "[00:00:02] You (en): hi\n[00:00:04] You (und): ⏳ pending\n"
    )
