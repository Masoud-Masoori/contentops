"""Tests for the thumbnail + GIF export bundle (_export_previews).

Standalone:  python tests/test_previews.py
Skips the render-dependent case cleanly if ffmpeg isn't installed.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

# Load the script module by path (filename is not an importable package).
_spec = importlib.util.spec_from_file_location(
    "make_remotion_infographic", _ROOT / "scripts" / "make_remotion_infographic.py")
mri = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mri)

_FFMPEG = shutil.which("ffmpeg")


def test_export_previews_no_mp4_returns_none():
    work = Path(tempfile.mkdtemp(prefix="contentops_prev_none_"))
    thumb, gif = mri._export_previews(work / "missing.mp4", work, 3.0)
    assert thumb is None and gif is None


def test_export_previews_creates_thumbnail_and_gif():
    if not _FFMPEG:
        print("    (SKIP: ffmpeg not installed)")
        return
    work = Path(tempfile.mkdtemp(prefix="contentops_prev_"))
    mp4 = work / "test.mp4"
    subprocess.run(
        [_FFMPEG, "-y", "-f", "lavfi", "-i",
         "testsrc=duration=3:size=320x320:rate=30", "-pix_fmt", "yuv420p", str(mp4)],
        capture_output=True,
    )
    assert mp4.exists(), "failed to synthesize test mp4"
    thumb, gif = mri._export_previews(mp4, work, 3.0)
    assert thumb is not None and thumb.exists() and thumb.stat().st_size > 0, "no thumbnail"
    assert gif is not None and gif.exists() and gif.stat().st_size > 0, "no gif"
    assert not (work / "_palette.png").exists(), "palette temp not cleaned up"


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
