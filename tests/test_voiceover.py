"""Tests for the voice-identity chain (rule #5): F5 ONLY -> fail-closed.
Kokoro removed 2026-05-30. NEVER a silent edge/SAPI swap on the auto path.

Standalone:  python tests/test_voiceover.py
All backends monkeypatched — no real F5/edge services touched.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops.animated_infographic import voiceover as V  # noqa: E402


def _tmp_wav() -> Path:
    return Path(tempfile.mkdtemp(prefix="contentops_vo_")) / "out.wav"


def _save():
    return (V._f5_health_ok, V._f5_synth, V._f5_warm_start, V._edge_synth)


def _restore(s):
    V._f5_health_ok, V._f5_synth, V._f5_warm_start, V._edge_synth = s


def _edge_must_not_run(*_a, **_k):
    raise AssertionError("edge-tts must NEVER be auto-selected (rule #5)")


def test_f5_primary_success():
    out = _tmp_wav()
    saved = _save()
    V._f5_health_ok = lambda: True
    V._f5_synth = lambda text, w: Path(w).write_bytes(b"0" * 6000)
    V._edge_synth = _edge_must_not_run
    try:
        res = V.synth_voiceover("hello sisterproject", out, backend="auto")
    finally:
        _restore(saved)
    assert res == out and out.exists() and out.stat().st_size > 5000


def test_f5_down_fails_closed_no_other_voice():
    out = _tmp_wav()
    saved = _save()
    V._f5_health_ok = lambda: False
    V._f5_warm_start = lambda: None
    V._edge_synth = _edge_must_not_run
    raised = False
    try:
        V.synth_voiceover("hi", out, backend="auto")
    except V.VoiceUnavailableError:
        raised = True
    finally:
        _restore(saved)
    assert raised, "F5 down must FAIL CLOSED — no Kokoro/edge/SAPI substitute"


def test_no_kokoro_symbol_remains():
    assert not hasattr(V, "_kokoro_synth"), "Kokoro must be fully removed"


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
