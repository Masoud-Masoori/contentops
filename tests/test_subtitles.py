"""Tests for deterministic subtitle timing + QA (rule #12).

Standalone:  python tests/test_subtitles.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops import subtitles as S  # noqa: E402

_SCRIPT = (
    "Most engineers never learned these commands. The shell is the fastest tool "
    "you own, yet ninety percent of developers misuse grep, find, and awk every "
    "single day. Here is the cheat sheet that fixes it, command by command, so "
    "you stop guessing and start shipping faster than your whole team."
)


def test_chunk_empty():
    assert S.chunk_script("") == []


def test_chunk_respects_max_chars():
    chunks = S.chunk_script(_SCRIPT)
    assert chunks, "expected some chunks"
    assert all(len(c) <= S.MAX_CHUNK_CHARS for c in chunks), \
        [len(c) for c in chunks]


def test_build_timing_monotonic_in_bounds():
    subs = S.build_subtitles(_SCRIPT, audio_seconds=30, fps=30)
    assert subs, "expected timed subtitles"
    total = 30 * 30
    prev = 0
    for s in subs:
        assert s["start"] >= prev, "non-monotonic"
        assert s["end"] > s["start"], "non-positive duration"
        assert s["end"] <= total + 1, "runs past audio"
        prev = s["end"]
    assert subs[-1]["end"] == total, "last chunk should clamp to audio end"


def test_qa_passes_for_built():
    subs = S.build_subtitles(_SCRIPT, audio_seconds=30, fps=30)
    ok, issues = S.qa_subtitles(subs, 30, 30)
    assert ok, issues


def test_qa_empty_is_ok():
    assert S.qa_subtitles([], 30, 30) == (True, [])


def test_qa_flags_too_fast():
    subs = [{"text": "x" * 80, "start": 0, "end": 5}]  # 80 chars in 0.16s
    ok, issues = S.qa_subtitles(subs, 30, 30)
    assert not ok and any("fast" in i for i in issues), issues


def test_qa_flags_overlap():
    subs = [{"text": "a", "start": 0, "end": 30},
            {"text": "b", "start": 10, "end": 40}]
    ok, issues = S.qa_subtitles(subs, 30, 30)
    assert not ok and any("overlap" in i for i in issues), issues


def _run() -> int:
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run())
