"""Tests for the publish approval gate (rule #8: never post without approval).

Standalone:  python tests/test_approval_gate.py
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
os.environ.pop("CONTENTOPS_AUTOPOST_ALL", None)  # don't let an env override skew tests

_spec = importlib.util.spec_from_file_location(
    "nightly_publisher", _ROOT / "scripts" / "nightly_publisher.py")
np = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(np)

from contentops import publish_now as pn          # noqa: E402
from contentops.agentic import loop as agentic_loop  # noqa: E402


def _mk_render(base: Path, name: str, approved) -> Path:
    d = base / name
    d.mkdir(parents=True)
    (d / "spec.json").write_text("{}", encoding="utf-8")
    mani = {"render_id": name, "topic": "T", "staged_at": "2026-05-29T00:00:00Z"}
    if approved is not None:
        mani["approved"] = approved
        mani["status"] = "approved" if approved else "pending_approval"
    (d / "manifest.json").write_text(json.dumps(mani), encoding="utf-8")
    return d


def test_run_loop_defaults_to_no_dispatch():
    default = inspect.signature(agentic_loop.run_loop).parameters["dispatch_after"].default
    assert default is False, f"run_loop must NOT auto-dispatch by default (got {default})"


def test_is_approved_variants():
    base = Path(tempfile.mkdtemp(prefix="contentops_appr_"))
    assert np._is_approved(_mk_render(base, "yes", True)) is True
    assert np._is_approved(_mk_render(base, "no", False)) is False
    assert np._is_approved(_mk_render(base, "none", None)) is False
    assert np._is_approved(base / "missing") is False


def test_pending_renders_excludes_unapproved():
    base = Path(tempfile.mkdtemp(prefix="contentops_pend_"))
    _mk_render(base, "approved_one", True)
    _mk_render(base, "pending_one", False)
    o_q, o_p = np.QUEUE_DIR, np._render_priority
    np.QUEUE_DIR = base
    np._render_priority = lambda d: 0.0
    try:
        names = [d.name for d in np._pending_renders()]
    finally:
        np.QUEUE_DIR, np._render_priority = o_q, o_p
    assert names == ["approved_one"], names


def test_publish_now_approve_helper():
    base = Path(tempfile.mkdtemp(prefix="contentops_pna_"))
    d = _mk_render(base, "r1", None)
    o_q = pn.QUEUE_DIR
    pn.QUEUE_DIR = base
    try:
        assert pn._set_manifest_approved("r1", True) is True
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        assert m["approved"] is True and m["status"] == "approved", m
        assert np._is_approved(d) is True, "publisher must see the approval"
        assert pn._set_manifest_approved("does_not_exist", True) is False
    finally:
        pn.QUEUE_DIR = o_q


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
