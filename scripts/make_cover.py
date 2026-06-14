"""make_cover.py — eye-catching cover / thumbnail (SisterProject cutout + topic-as-page + Your Brand).

Renders the Remotion CoverCard as a STILL (fast — `npx remotion still`, not a video
render) at 9:16 / 1:1 / 16:9 so one cover fits every platform. Owned-tools only:
SisterProject's transparent cutout (rembg, local) + Remotion. No AI image gen, no paid API.

Usage:
  .venv/Scripts/python.exe scripts/make_cover.py --topic "Nvidia's Rubin AI chip" --kicker "AI NEWS"
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REMOTION_DIR = ROOT / "data" / "remotion_renders" / "openai-security-explainer"
PUBLIC_COVER = REMOTION_DIR / "public" / "generated" / "cover"
CUTOUT = ROOT / "data" / "assets" / "sisterproject_photo" / "sisterproject_cutout.png"
OUT_ROOT = ROOT / "outputs" / "covers"

ASPECTS = {"9x16": "Cover9x16", "1x1": "Cover1x1", "16x9": "Cover16x9"}


def slugify(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")[:80] or "cover"


def _regen_cutout() -> bool:
    """Regenerate the clean transparent SisterProject cutout from sisterproject_main.png (rembg
    isnet-general-use + crop the bottom to drop the hand). The cutout is gitignored,
    so this self-heals on a fresh checkout. Returns True on success."""
    src = ROOT / "data" / "assets" / "sisterproject_photo" / "sisterproject_main.png"
    if not src.exists():
        return False
    try:
        from rembg import remove
        from PIL import Image
        try:
            from rembg import new_session
            sess = new_session("isnet-general-use")
        except Exception:
            sess = None
        img = Image.open(src).convert("RGBA")
        out = remove(img, session=sess) if sess else remove(img)
        bbox = out.getbbox()
        if bbox:
            out = out.crop(bbox)
        w, h = out.size
        out = out.crop((0, 0, w, int(h * 0.74)))   # head+torso; drop the hand
        CUTOUT.parent.mkdir(parents=True, exist_ok=True)
        out.save(CUTOUT)
        print(f"[cover] regenerated clean cutout -> {CUTOUT} ({out.size})")
        return True
    except Exception as ex:
        print(f"[cover] cutout regen failed: {type(ex).__name__}: {ex}")
        return False


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog="make_cover")
    ap.add_argument("--topic", required=True)
    ap.add_argument("--kicker", default="AI NEWS")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    slug = slugify(args.topic)
    out_dir = Path(args.out) if args.out else OUT_ROOT / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    PUBLIC_COVER.mkdir(parents=True, exist_ok=True)

    if not CUTOUT.exists():
        _regen_cutout()   # self-heal: cutout is gitignored
    sisterproject_url = ""
    if CUTOUT.exists():
        # Stage the cutout for staticFile(). The shared 'sisterproject.png' can be locked
        # by a concurrent render (Windows: Access denied on overwrite), which used
        # to crash the whole cover. Be resilient: reuse an identical existing copy,
        # else write a UNIQUE filename so renders never contend for one file.
        src_size = CUTOUT.stat().st_size
        staged = PUBLIC_COVER / "sisterproject.png"
        try:
            if not (staged.exists() and staged.stat().st_size == src_size):
                shutil.copy(CUTOUT, staged)
            sisterproject_url = "generated/cover/sisterproject.png"
        except PermissionError:
            uniq = PUBLIC_COVER / f"sisterproject_{src_size}.png"
            try:
                if not uniq.exists():
                    shutil.copy(CUTOUT, uniq)
                sisterproject_url = f"generated/cover/{uniq.name}"
                print(f"[cover] sisterproject.png locked — staged unique {uniq.name}")
            except Exception as ex:
                print(f"[warn] could not stage SisterProject cutout ({type(ex).__name__}); cover without portrait")
    else:
        print("[warn] no SisterProject cutout and could not regenerate from sisterproject_main.png")

    props = {"topic": args.topic, "kicker": args.kicker, "sisterproject_url": sisterproject_url}
    props_path = out_dir / "cover_props.json"
    props_path.write_text(json.dumps(props, ensure_ascii=False), encoding="utf-8")

    npx = shutil.which("npx") or "npx"
    made = []
    for aspect, comp in ASPECTS.items():
        out_png = out_dir / f"cover_{aspect}.png"
        cmd = [npx, "remotion", "still", "src/index.ts", comp, str(out_png.absolute()),
               "--props", str(props_path.absolute()), "--timeout", "120000"]
        r = subprocess.run(cmd, cwd=str(REMOTION_DIR), capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode == 0 and out_png.exists():
            made.append(out_png)
            print(f"  cover {aspect}: {out_png} ({out_png.stat().st_size:,} bytes)")
        else:
            print(f"  cover {aspect} FAILED rc={r.returncode}: {(r.stderr or r.stdout or '')[-500:]}")

    print(f"Done. {len(made)}/{len(ASPECTS)} covers in {out_dir}")
    return 0 if made else 2


if __name__ == "__main__":
    raise SystemExit(main())
