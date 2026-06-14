"""Tests for contentops.ledger — shipped ledger + duplicate detection.

Runs standalone (no pytest required):  python tests/test_ledger.py
Also pytest-discoverable.  Uses a throwaway DB via CONTENTOPS_DB_PATH so the
real data/contentops.db is never touched.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

# Redirect storage to a throwaway DB BEFORE importing the package.
_TMP_DB = Path(tempfile.gettempdir()) / "contentops_ledger_test.db"
os.environ["CONTENTOPS_DB_PATH"] = str(_TMP_DB)
if _TMP_DB.exists():
    _TMP_DB.unlink()

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from contentops import db, ledger as L  # noqa: E402


def _wipe() -> None:
    with db.connect() as con:
        con.execute("DELETE FROM shipped_ledger")


# ── hashing ──────────────────────────────────────────────────────────────────

def test_text_hash_normalizes():
    assert L.text_hash("Hello   World") == L.text_hash("hello world")
    assert L.text_hash("a") != L.text_hash("b")


def test_json_hash_key_order_independent():
    assert L.json_hash({"a": 1, "b": 2}) == L.json_hash({"b": 2, "a": 1})
    assert L.json_hash({"a": 1}) != L.json_hash({"a": 2})


def test_file_hash():
    p = Path(tempfile.gettempdir()) / "contentops_fh_test.bin"
    p.write_bytes(b"sisterproject-voice")
    assert L.file_hash(p) == hashlib.sha256(b"sisterproject-voice").hexdigest()
    p.unlink()
    assert L.file_hash(p) is None  # missing -> None


# ── normalization ────────────────────────────────────────────────────────────

def test_normalize_topic():
    # punctuation / case / filler collapse to the same key
    assert L.normalize_topic("What is Google's TPU?") == L.normalize_topic("google TPU")
    assert "ai" in L.content_words("Why AI Needs GPUs")
    assert "the" not in L.content_words("the agent loop")  # stopword removed


# ── record + retrieve ────────────────────────────────────────────────────────

def test_record_and_get():
    _wipe()
    L.record_generated("c1", "Kubernetes Networking Explained",
                        source_urls=["https://example.com/k8s"],
                        script_hash="sh1", visual_hash="vh1", voiceover_hash="oh1",
                        template="dense_architecture", renderer="remotion_linkedin_arch")
    e = L.get("c1")
    assert e is not None
    assert e["status"] == "generated"
    assert e["source_urls"] == ["https://example.com/k8s"]
    assert e["script_hash"] == "sh1"


def test_record_idempotent():
    _wipe()
    L.record_generated("c1", "Topic A")
    L.record_generated("c1", "Topic A", script_hash="late")  # re-record same id
    assert len(L.all_entries()) == 1
    assert L.get("c1")["script_hash"] == "late"


# ── duplicate detection ──────────────────────────────────────────────────────

def test_exact_topic_duplicate():
    _wipe()
    L.record_generated("c1", "Kubernetes Networking Explained")
    v = L.check_duplicate("kubernetes networking explained!")
    assert v["verdict"] == "duplicate", v


def test_reused_asset_duplicate():
    _wipe()
    L.record_generated("c1", "Original Topic", script_hash="SCRIPT_HASH_X")
    # totally different topic but the SAME script -> reused asset (rule #7)
    v = L.check_duplicate("A Brand New Unrelated Headline", script_hash="SCRIPT_HASH_X")
    assert v["verdict"] == "duplicate", v
    assert "reused script" in v["reason"]


def test_near_duplicate_shared_term_tpu():
    """The exact failure that shipped today: GPUs/TPUs then Google's TPU."""
    _wipe()
    L.record_generated("c1", "Why AI Needs GPUs and TPUs")
    v = L.check_duplicate("What is Google's TPU")
    assert v["verdict"] == "near_duplicate", v
    assert "tpu" in v["reason"].lower()


def test_unrelated_is_ok():
    _wipe()
    L.record_generated("c1", "Why AI Needs GPUs and TPUs")
    v = L.check_duplicate("Postgres index internals")
    assert v["verdict"] == "ok", v


def test_generic_overlap_not_flagged():
    _wipe()
    L.record_generated("c1", "AI news roundup")
    # only the generic word 'ai' is shared -> must NOT flag
    v = L.check_duplicate("AI weekly digest")
    assert v["verdict"] == "ok", v


def test_weak_overlap_not_flagged():
    _wipe()
    L.record_generated("c1", "Last week the ByteByteGo Newsletter passed 1 million subscribers")
    v = L.check_duplicate("System Design: Scaling Webhooks to 10 Million Events/Day")
    assert v["verdict"] == "ok", v


def test_contraction_and_number_overlap_not_flagged():
    _wipe()
    L.record_generated("c1", "AI isn't replacing engineers")
    assert L.check_duplicate("Nginx isn't just a web server")["verdict"] == "ok"

    _wipe()
    L.record_generated("c2", "Meta will cut 10% of employees")
    v = L.check_duplicate("System Design Series - 10")
    assert v["verdict"] == "ok", v


def test_generic_system_design_overlap_not_flagged():
    _wipe()
    L.record_generated("c1", "Payment Gateway System Design")
    v = L.check_duplicate("System Design Series - 9")
    assert v["verdict"] == "ok", v


def test_launch_overlap_not_flagged():
    _wipe()
    L.record_generated("c1", "Meta Google OpenAI staff leaving to launch AI startups")
    v = L.check_duplicate("New cohort based course launch: Build with Claude Code")
    assert v["verdict"] == "ok", v


def test_last_overlap_not_flagged():
    _wipe()
    L.record_generated("c1", "Last week the ByteByteGo Newsletter passed 1 million subscribers")
    v = L.check_duplicate("Last Day to Enroll: Become an AI Engineer")
    assert v["verdict"] == "ok", v


def test_exclude_self():
    _wipe()
    L.record_generated("c1", "Vector Databases 101")
    v = L.check_duplicate("Vector Databases 101", exclude_content_id="c1")
    assert v["verdict"] == "ok", v


def test_recency_window():
    _wipe()
    L.record_generated("old", "Why AI Needs GPUs and TPUs")
    old_ts = (L._now_dt() - timedelta(days=60)).isoformat()
    with db.connect() as con:
        con.execute("UPDATE shipped_ledger SET created_at=? WHERE content_id=?",
                    (old_ts, "old"))
    # shared-term near-dup must NOT fire outside the window...
    assert L.check_duplicate("What is Google's TPU")["verdict"] == "ok"
    # ...but an exact topic match is a duplicate at ANY age.
    assert L.check_duplicate("why ai needs gpus and tpus")["verdict"] == "duplicate"


# ── status lifecycle ─────────────────────────────────────────────────────────

def test_status_lifecycle():
    _wipe()
    L.record_generated("c1", "Topic", script_hash="s")
    L.mark_reviewed("c1")
    assert L.get("c1")["status"] == "reviewed"
    L.mark_posted("c1", "youtube", "https://youtu.be/abc")
    e = L.get("c1")
    assert e["status"] == "posted"
    assert e["posts"][0]["platform"] == "youtube"
    L.mark_analysed("c1", {"youtube": {"views": 120, "likes": 9}})
    e = L.get("c1")
    assert e["status"] == "analysed"
    assert e["engagement"]["youtube"]["views"] == 120


def test_backfill_from_logs():
    _wipe()
    work = Path(tempfile.mkdtemp(prefix="contentops_bf_"))
    rid = "agentic_topic_a_111"
    (work / "queue" / rid).mkdir(parents=True)
    (work / "queue" / rid / "manifest.json").write_text(json.dumps({
        "render_id": rid,
        "topic": "Topic A About Widgets",
        "agentic_action": {"template": "dense_architecture",
                           "renderer_id": "remotion_linkedin_arch"},
        "staged_at": L._now(),
    }), encoding="utf-8")
    (work / "post_log.jsonl").write_text(json.dumps({
        "status": "posted", "render_dir": f"D:/x/{rid}",
        "platform": "youtube", "url": "https://youtu.be/zzz", "posted_at": L._now(),
    }) + "\n", encoding="utf-8")
    (work / "outcomes.jsonl").write_text(
        json.dumps({"cycle_id": "c999", "timestamp": L._now(),
                    "action": {"topic": "A Different Theme On Gadgets", "template": "t"},
                    "route": {"renderer_id": "r"}}) + "\n"
        + json.dumps({"cycle_id": "cdup", "timestamp": L._now(),
                      "action": {"topic": "Topic A About Widgets"}}) + "\n",
        encoding="utf-8")

    stats = L.backfill_from_logs(
        outcomes_path=work / "outcomes.jsonl",
        post_log_path=work / "post_log.jsonl",
        queue_root=work / "queue",
    )
    e = L.get(rid)
    assert e is not None and e["status"] == "posted", e
    assert e["posts"][0]["platform"] == "youtube", e
    assert L.get("c999") is not None, "outcomes-only topic missing"
    assert stats["skipped"] >= 1, stats          # the re-listed widgets topic
    assert stats["generated"] == 2, stats         # widgets (queue) + gadgets (outcomes)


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
