"""Tests for the shipped-ledger advance hook in publish_now._log_post.

Standalone:  python tests/test_publish_ledger.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_TMP_DB = Path(tempfile.gettempdir()) / "contentops_publish_ledger_test.db"
os.environ["CONTENTOPS_DB_PATH"] = str(_TMP_DB)
if _TMP_DB.exists():
    _TMP_DB.unlink()

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops import db, ledger as L  # noqa: E402
from contentops import publish_now as pn  # noqa: E402

# Redirect the post-log so the test never touches data/post_log.jsonl.
pn.POST_LOG = Path(tempfile.gettempdir()) / "contentops_pl_postlog.jsonl"


def _wipe() -> None:
    if pn.POST_LOG.exists():
        pn.POST_LOG.unlink()
    with db.connect() as con:
        con.execute("DELETE FROM shipped_ledger")


def _setup_render(topic: str) -> Path:
    work = Path(tempfile.mkdtemp(prefix="contentops_pl_"))
    rd = work / "agentic_test_render_1"
    rd.mkdir(parents=True)
    (rd / "manifest.json").write_text(
        json.dumps({"render_id": rd.name, "topic": topic}), encoding="utf-8")
    return rd


def test_log_post_advances_ledger_from_manifest():
    _wipe()
    rd = _setup_render("A Fresh Dashboard Topic")
    pn._log_post({"status": "posted", "render_dir": str(rd),
                  "platform": "youtube", "url": "https://y/1"})
    e = L.get(rd.name)
    assert e is not None and e["status"] == "posted", e
    assert e["topic"] == "A Fresh Dashboard Topic", e
    assert e["posts"][0]["platform"] == "youtube", e


def test_failed_post_not_recorded():
    _wipe()
    rd = _setup_render("Should Not Record")
    pn._log_post({"status": "failed", "render_dir": str(rd),
                  "platform": "x", "error": "timeout"})
    assert L.get(rd.name) is None


def test_second_platform_appends():
    _wipe()
    rd = _setup_render("Multi Platform Topic")
    pn._log_post({"status": "posted", "render_dir": str(rd),
                  "platform": "youtube", "url": "u1"})
    pn._log_post({"status": "posted", "render_dir": str(rd),
                  "platform": "instagram", "url": "u2"})
    e = L.get(rd.name)
    assert len(e["posts"]) == 2, e
    assert {p["platform"] for p in e["posts"]} == {"youtube", "instagram"}


def test_linkedin_verify_failed_is_retryable_not_hard_blocked():
    _wipe()
    pn.POST_LOG.write_text(
        json.dumps({
            "timestamp": "2026-06-06T05:37:27+00:00",
            "render_dir": "D:/tmp/render_a",
            "platform": "linkedin",
            "status": "verify_failed",
        }) + "\n",
        encoding="utf-8",
    )
    st = pn._dispatch_state("render_a", "linkedin")
    assert st["hard_blocked"] is False, st
    assert st["retry_attempts"] == 1, st


def test_non_linkedin_verify_failed_still_hard_blocks():
    _wipe()
    pn.POST_LOG.write_text(
        json.dumps({
            "timestamp": "2026-06-06T05:37:27+00:00",
            "render_dir": "D:/tmp/render_b",
            "platform": "instagram",
            "status": "verify_failed",
        }) + "\n",
        encoding="utf-8",
    )
    st = pn._dispatch_state("render_b", "instagram")
    assert st["hard_blocked"] is True, st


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
