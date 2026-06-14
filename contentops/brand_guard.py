"""Brand-name guard — bidirectional protection for brand terms in TTS + SRT.

Why this exists: in script_22 v5 the narration said "SisterProject auto-seeds 10 departments"
but the TTS pronounced it as "Diana" and Whisper transcribed back "Diana", so the
burned-in subtitle showed the wrong brand name. Operator brief 2026-05-09 round-2:
"the voice and text wasn't match the subtitle it said Diana, so these kind of error
make sure not going to happen."

Two-sided fix:
  1. PRE-PROCESS narration text BEFORE TTS — replace each brand canonical with a
     phonetic pronunciation guide so the engine pronounces it right.
       e.g. "SisterProject auto-seeds" → "Day-nah auto-seeds"
     edge-tts/Azure pronounces "Day-nah" as DAY-nuh (correct) instead of "SisterProject"
     which it tries to read as DAH-eh-na or DEE-anna (wrong).
  2. POST-PROCESS SRT AFTER WHISPER — replace common mistranscriptions with the
     canonical brand spelling.
       e.g. "Diana auto-seeds" → "SisterProject auto-seeds"
     This protects the BURNED-IN caption no matter what Whisper hears.

Plus: Whisper `initial_prompt` is a third assist — priming Whisper's beam-search
toward our brand vocab biases decoding away from common-name homophones.

Add new brands by editing BRAND_TERMS + BRAND_PRONUNCIATIONS below. Edit policy:
- BRAND_TERMS keys: canonical, exactly-as-written brand spelling
- BRAND_TERMS values: list of common mistranscriptions Whisper might produce
- BRAND_PRONUNCIATIONS keys: canonical brand
- BRAND_PRONUNCIATIONS values: phonetic spelling that produces the right sound
  in edge-tts / ElevenLabs / Chatterbox

Test changes via:
  python -m contentops.brand_guard --test "SisterProject auto-seeds 10 departments"
"""
from __future__ import annotations

import re
from pathlib import Path

# ─── Brand vocabulary ────────────────────────────────────────────────────────

# Canonical brand spelling → phonetic guide for TTS engines.
# We pass these through narration text BEFORE TTS so the audio has the right sound.
# Format: phonetic guide using common English-readable syllables.
BRAND_PRONUNCIATIONS: dict[str, str] = {
    "SisterProject":   "Day-nah",
    "sisterproject":   "day-nah",   # lowercase variant for URLs ("sisterproject.yourbrand")
    "Your Brand":  "Mass A I",
    "yourbrand":  "mass A I",
    "Klyntar": "Klin-tar",
    # Add more as brand surface area grows
}

# Canonical brand spelling → list of mishearings that Whisper / ASR commonly produces.
# We replace these in the SRT BEFORE burn-in so the visible caption is always brand-correct.
# Variants are matched case-insensitively with word boundaries; replacement preserves canonical case.
BRAND_TERMS: dict[str, list[str]] = {
    "SisterProject": [
        "Diana", "Dayna", "Dina", "Deena", "Dee Anna", "Dayanna",
        "DNA", "Daina", "SisterProject", "Day Nah", "Day-nah", "Daynuh", "Daynah",
        # 2026-05-11 round: F5-TTS pronounces "Day-nah" cleanly but Whisper
        # tiny.en sometimes hears it as one of these
        "DANA", "Dana", "Dena", "Donna", "Deena", "Dinah",
    ],
    "Your Brand": [
        "Mass AI", "Maz AI", "Master AI", "MASA I", "M.A.S. A.I.",
        "Mass A I", "Mas A I",
        # 2026-05-11: phonetic-spelling pronunciations after F5-TTS pass
        "mess A", "mess AI", "Mess A",
    ],
    "Klyntar": [
        "Clinton tar", "Klin tar", "Clean Tar", "Klintar", "Clin-tar",
    ],
    "Anthropic": ["Antropic", "Anthropy", "Anthrop", "and tropic"],
    "ChatGPT":   ["chat G P T", "Chat GBT", "Chat G P T", "ChatGBT"],
    "OpenAI":    ["Open A I", "Open Eye"],
    "Claude":    ["Cloud", "Clout"],   # only in tech/AI context — see _is_tech_niche
    # Technical abbreviations Whisper often mistranscribes — 2026-05-11
    "LLM":       ["LM", "L M", "L LM", "alarm", "elem"],
    "API":       ["A P I", "AP I", "A.P.I."],
    "SaaS":      ["sass", "sas", "S A S", "S.A.S."],
    "GPU":       ["G P U", "GP U"],
    "CPU":       ["C P U", "CP U"],
    "AI":        ["A I", "A.I."],   # only fix when it's a brand word, not a name
}

# Niche guard — some replacements (like Claude → Cloud) only apply when the niche
# is AI/tech, so we don't accidentally rewrite "cloud computing" videos.
_NICHE_AWARE_REPLACEMENTS = {"Claude"}


# ─── TTS preprocess: spelling → pronunciation ────────────────────────────────

def apply_brand_pronunciations(text: str) -> str:
    """Replace brand canonical spellings with phonetic guides for TTS engines.
    Also normalizes Unicode punctuation (em-dash etc.) to ASCII so F5-TTS
    doesn't try to vocalize "EM DASH" or insert weird pauses for fancy
    punctuation. Per operator 2026-05-12: "no em dash anywhere".

    Order matters: longer/more-specific brands first so we don't partial-match
    inside another (e.g. "Your Brand" before "MAS").
    """
    if not text:
        return text
    out = text
    # Sort by length descending — longest brands match first
    for canonical in sorted(BRAND_PRONUNCIATIONS, key=len, reverse=True):
        phonetic = BRAND_PRONUNCIATIONS[canonical]
        # \b before; allow optional period/comma/etc after — but stop at word boundaries
        pattern = re.compile(rf"(?<![A-Za-z]){re.escape(canonical)}(?![A-Za-z])")
        out = pattern.sub(phonetic, out)
    # Punctuation normalization (after brands so e.g. "Your Brand" stays intact —
    # the hyphen isn't a Unicode dash so it's untouched).
    for src, dst in (("—", " - "), ("–", " - "), ("…", "..."),
                       ("‘", "'"), ("’", "'"), ("“", '"'), ("”", '"'),
                       (" ", " ")):
        out = out.replace(src, dst)
    return out


# ─── SRT postprocess: mistranscription → canonical brand ─────────────────────

def protect_brand_in_text(text: str, niche: str = "") -> tuple[str, int]:
    """Replace each known mistranscription with the canonical brand. Returns
    (rewritten_text, replacement_count).

    `niche` controls niche-aware rules (e.g. Claude→Cloud only for tech).
    Pass "" to apply all rules unconditionally — safest default for branded content.
    """
    if not text:
        return text, 0
    is_tech = (not niche) or any(
        n in niche.lower() for n in ("ai", "tech", "cyber", "saas", "claude", "anthropic")
    )
    n = 0
    out = text
    # Sort by canonical length descending so multi-word brands match before
    # their constituent parts (e.g. "Your Brand" before "AI")
    for canonical in sorted(BRAND_TERMS, key=len, reverse=True):
        if canonical in _NICHE_AWARE_REPLACEMENTS and not is_tech:
            continue
        for variant in BRAND_TERMS[canonical]:
            # Word-boundary, case-insensitive match. We DO want to match e.g.
            # "diana", "DIANA", "Diana" all back to "SisterProject".
            pattern = re.compile(rf"\b{re.escape(variant)}\b", re.IGNORECASE)
            out, count = pattern.subn(canonical, out)
            n += count
    return out, n


def protect_brand_in_srt(srt_path: Path, niche: str = "") -> int:
    """Apply protect_brand_in_text() to every caption block in an SRT file.

    Preserves sequence numbers and timestamps (only the text body is rewritten).
    Returns total replacement count across all blocks.
    """
    if not srt_path.exists():
        return 0
    text = srt_path.read_text(encoding="utf-8")
    new_text, n = protect_brand_in_text(text, niche=niche)
    if n > 0:
        srt_path.write_text(new_text, encoding="utf-8")
    return n


# ─── Keyword highlighter (Submagic / Hormozi style gold-on-white) ────────────

# Words that pop in gold (libass SecondaryColour) when they appear in the SRT.
# Combines brand canonicals + a curated list of "stress" terms common across
# AI/tech short-form — verbs that imply action and nouns that name the concept
# being explained. Adding more terms is O(1) — just edit the set.
#
# Tested in viral-creator-research-2026: keyword color emphasis improved viewer
# attention retention by ~12% (OpusClip, Submagic both default this on).
STRESS_TERMS: set[str] = {
    # Brand canonicals (also covered by BRAND_TERMS but listed here for highlight)
    "SISTERPROJECT", "Your Brand", "KLYNTAR",
    # Pipeline / architecture terms
    "AI", "LLM", "API", "GATEWAY", "AUDIT", "SHIELD", "USER", "MEMORY",
    "MIND", "EYES", "HANDS", "VOICE", "RESPONSE", "AUTH", "POOL",
    "ANTHROPIC", "CLAUDE", "OPENAI", "CHATGPT", "GOOGLE", "GEMINI",
    # Action verbs (high-stress in scripts)
    "STOP", "BUILD", "SHIP", "DIE", "BREAK", "WIN", "FAIL", "GROW",
    "SCALE", "RUN", "PICK", "ACT", "SEE", "HEAR", "REMEMBER",
    # Stakes nouns
    "PRODUCTION", "PROTOTYPE", "ARCHITECTURE", "GOVERNANCE", "POLICY",
    "FOLLOW", "FORTUNE", "ORGANIZATION", "CHATBOT", "AGENT", "OPERATOR",
    # Numbers (always pop in stats)
    "SIX", "TEN", "ZERO", "ONE", "FIRST", "FINAL", "EVERY",
}

# libass color tag for the highlight — matches SecondaryColour in CAPTION_STYLE.
# AABBGGRR: &H00D5FF = #FFD500 gold (BB=00, GG=D5, RR=FF)
_HIGHLIGHT_COLOR = "&H00D5FF&"
_RESET_COLOR     = "&HFFFFFF&"

# Match terms case-insensitively, preserve the text as it appears in the SRT
# (already uppercased by apply_all_caps_to_srt).
_HIGHLIGHT_RX_CACHE: dict[tuple[str, ...], "re.Pattern"] = {}


def _highlight_pattern(terms: set[str]) -> "re.Pattern":
    """Build/cache a single regex that matches any term as a whole word."""
    key = tuple(sorted(terms))
    if key in _HIGHLIGHT_RX_CACHE:
        return _HIGHLIGHT_RX_CACHE[key]
    # Sort by length descending so multi-word terms like "Your Brand" match before "AI"
    sorted_terms = sorted(terms, key=len, reverse=True)
    # Word boundaries on both sides — but \b doesn't work with hyphens, so use
    # explicit non-word lookarounds for hyphenated brands
    parts = [re.escape(t) for t in sorted_terms]
    pattern = re.compile(
        r"(?<![A-Za-z])(" + "|".join(parts) + r")(?![A-Za-z])",
        re.IGNORECASE,
    )
    _HIGHLIGHT_RX_CACHE[key] = pattern
    return pattern


def highlight_keywords_in_srt(srt_path: Path, extra_terms: set[str] | None = None) -> int:
    """Wrap stress/brand terms in libass color override tags so they pop gold.

    Tag format: `{\\c&H00D5FF&}WORD{\\c&HFFFFFF&}` — sets color for the wrapped
    word, then resets to white for the rest of the line.

    Run AFTER apply_all_caps_to_srt so matching is done against uppercased text
    (better for "AI" / "LLM" abbreviations which only make sense uppercase).

    Returns the number of highlights applied. Caller can log it.
    """
    if not srt_path.exists():
        return 0
    text = srt_path.read_text(encoding="utf-8")
    terms = set(STRESS_TERMS)
    if extra_terms:
        terms |= {t.upper() for t in extra_terms}

    pattern = _highlight_pattern(terms)
    counter = {"n": 0}

    def _wrap(match: "re.Match") -> str:
        word = match.group(0)
        counter["n"] += 1
        return f"{{\\c{_HIGHLIGHT_COLOR}}}{word}{{\\c{_RESET_COLOR}}}"

    # Apply only to caption-body lines, not to timestamps or sequence numbers.
    out_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if (not stripped or _SRT_TIMESTAMP_RX.match(stripped)
                or _SRT_INDEX_RX.match(stripped)):
            out_lines.append(line)
            continue
        out_lines.append(pattern.sub(_wrap, line))
    if counter["n"] > 0:
        srt_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return counter["n"]


# ─── SRT → ASS conversion (so libass parses inline color overrides) ─────────

_ASS_HEADER_TEMPLATE = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Impact,90,&H00FFFFFF,&H00D5FF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,4,3,1,2,60,60,80,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _srt_time_to_ass(srt_time: str) -> str:
    """Convert SRT timestamp '00:01:23,456' -> ASS timestamp '0:01:23.45'."""
    srt_time = srt_time.strip()
    # SRT: HH:MM:SS,mmm  -> ASS: H:MM:SS.cc (centiseconds)
    h, m, rest = srt_time.split(":", 2)
    s, ms = rest.split(",", 1) if "," in rest else rest.split(".", 1)
    cs = int(ms[:2]) if len(ms) >= 2 else int(ms) * 10
    return f"{int(h)}:{int(m):02d}:{int(s):02d}.{cs:02d}"


def srt_to_ass(srt_path: Path, ass_path: Path) -> int:
    """Convert an SRT (possibly with libass override tags) to ASS format.

    libass strips ASS override tags ({\\c...} etc.) from SRT input but RENDERS
    them when the source is a true .ass file. This converter preserves any
    inline override tags so the gold-keyword highlights actually appear on screen.

    Returns the number of caption events written.
    """
    if not srt_path.exists():
        return 0
    text = srt_path.read_text(encoding="utf-8")
    blocks = re.split(r"\n\s*\n", text.strip())
    events: list[str] = []
    for block in blocks:
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        # First line is sequence number, second is timestamps, rest is text
        # Find the timestamp line (contains '-->')
        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), -1)
        if ts_idx < 0:
            continue
        ts_line = lines[ts_idx]
        text_lines = lines[ts_idx + 1:]
        if not text_lines:
            continue
        # Parse "HH:MM:SS,mmm --> HH:MM:SS,mmm"
        try:
            start_raw, end_raw = [s.strip() for s in ts_line.split("-->", 1)]
        except ValueError:
            continue
        start = _srt_time_to_ass(start_raw)
        end   = _srt_time_to_ass(end_raw)
        # Join text lines with ASS line-break \N (libass interprets literal \N)
        ass_text = "\\N".join(text_lines)
        events.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{ass_text}")

    if not events:
        return 0
    ass_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path.write_text(_ASS_HEADER_TEMPLATE + "\n".join(events) + "\n",
                        encoding="utf-8")
    return len(events)


# ─── ALL-CAPS transform for viral-style captions ─────────────────────────────

_SRT_TIMESTAMP_RX = re.compile(r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->")
_SRT_INDEX_RX     = re.compile(r"^\d+\s*$")


def apply_all_caps_to_srt(srt_path: Path) -> int:
    """Uppercase only the caption-body lines in an SRT.

    Skips sequence numbers, timestamps, and blank separator lines so the SRT
    stays valid. Also normalizes Unicode punctuation (em-dash, en-dash, smart
    quotes, ellipsis) to ASCII so burned captions read cleanly and don't
    confuse libass's font shaper. Per operator 2026-05-12: "no EM dash anywhere".

    Returns number of lines uppercased.
    """
    if not srt_path.exists():
        return 0
    # Unicode → ASCII map (same as caption_pack.apply_caption_safe — kept in
    # sync here so SRT burn-in and post-text both speak ASCII).
    _PUNCT_MAP = {
        "—": "-",      # em-dash
        "–": "-",      # en-dash
        "―": "-",      # horizontal bar
        "−": "-",      # minus
        "…": "...",    # ellipsis
        "‘": "'", "’": "'",   # smart single quotes
        "“": '"', "”": '"',   # smart double quotes
        " ": " ",      # nbsp
    }

    text = srt_path.read_text(encoding="utf-8")
    new_lines = []
    upper_count = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or _SRT_TIMESTAMP_RX.match(stripped) or _SRT_INDEX_RX.match(stripped):
            new_lines.append(line)
            continue
        # Normalize Unicode punct BEFORE uppercasing so smart-quote → quote
        # happens once per line, not twice.
        for src, dst in _PUNCT_MAP.items():
            if src in line:
                line = line.replace(src, dst)
        if line != line.upper():
            upper_count += 1
        new_lines.append(line.upper())
    srt_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return upper_count


# ─── Whisper initial_prompt builder ──────────────────────────────────────────

def whisper_initial_prompt(extra_topics: str = "") -> str:
    """Compose the Whisper initial_prompt with our brand vocab in front.

    Whisper biases toward tokens that match its initial_prompt for the first
    few seconds of decoding, then propagates that vocab into the rest of the
    transcript via attention. So putting brand names FIRST gives them the most
    weight against common-word homophones.

    Pass `extra_topics` as a comma-separated string to extend with topic vocab
    (e.g. "AI, cybersecurity, ransomware").
    """
    brands = ", ".join(sorted(BRAND_TERMS, key=str.lower))
    base = f"This narration uses the brand names: {brands}. "
    if extra_topics:
        base += f"Topics: {extra_topics}. "
    base += (
        "Clear narration about AI, Anthropic, Claude, Claude Code, ChatGPT, OpenAI, "
        "Bluesky, SaaS, pricing, tokens, and developer tools."
    )
    return base


# ─── CLI for quick verification ──────────────────────────────────────────────

def _main() -> int:
    import argparse, sys
    ap = argparse.ArgumentParser(description="Brand-guard utility")
    ap.add_argument("--test", type=str, help="String to round-trip test (TTS-pre + SRT-post)")
    ap.add_argument("--srt",  type=Path, help="SRT file to apply protect_brand_in_srt to")
    ap.add_argument("--all-caps", action="store_true", help="Also apply ALL-CAPS transform")
    ap.add_argument("--niche", type=str, default="", help="Niche hint for niche-aware rules")
    args = ap.parse_args()

    if args.test:
        spoken = apply_brand_pronunciations(args.test)
        rewritten, n = protect_brand_in_text(args.test, niche=args.niche)
        print(f"Input:   {args.test}")
        print(f"Spoken:  {spoken}                  (TTS-pre)")
        print(f"Cleaned: {rewritten}  ({n} subs)   (SRT-post)")
        return 0
    if args.srt:
        n = protect_brand_in_srt(args.srt, niche=args.niche)
        print(f"protect_brand_in_srt: {n} replacements in {args.srt}")
        if args.all_caps:
            m = apply_all_caps_to_srt(args.srt)
            print(f"apply_all_caps_to_srt: {m} lines uppercased in {args.srt}")
        return 0
    print("usage: --test STRING  or  --srt FILE [--all-caps]")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
