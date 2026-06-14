"""Context-aware reply drafter using local LLM (Qwen3-8B via llama-server at :8080).

Public functions:
    classify_reply(text) -> dict
        Categorizes a prospect's reply into one of:
            interested | objection | question | decline | booked | neutral
        plus a short rationale and any extracted entities (e.g. proposed meeting time).

    draft_response(state, reply_text, next_slot) -> dict
        Given the prospect's state + their latest reply, drafts the next message
        (Msg2 or Msg3) referencing what they said. Returns:
            {"text": "...", "rationale": "...", "risk_flags": [...]}

    draft_msg1(state) -> dict
        Drafts the post-accept Msg1 (value bomb) tailored to the prospect's hooks.

Style guide:
    Loaded from data/campaigns/linkedin/outreach/messaging.md so the LLM stays in
    voice. Hard cap: 600 chars per chunk (LinkedIn safe + readable). For Msg1 we
    split into 2-3 chunks (La Growth Machine "Real Chat Mode" doubles reply rate).

Why local LLM:
    Cheap (free), fast (12.8 tok/s), and the operator's CLAUDE.md rule says
    delegate mechanical generation to local. Output quality on this constrained
    task (200-600 char tailored message in a known voice) is strong enough.
    Claude reviews the draft via the approval queue anyway.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("contentops.social.reply_drafter")

LLAMA_URL = "http://127.0.0.1:8080"
CAMPAIGN_ROOT = Path(__file__).resolve().parents[2] / "data" / "campaigns" / "linkedin" / "outreach"
MESSAGING_GUIDE = CAMPAIGN_ROOT / "messaging.md"


def _llama_chat(messages: list[dict], temperature: float = 0.4, max_tokens: int = 600) -> str:
    """Direct call to llama-server's /v1/chat/completions (OpenAI-compatible).

    NOTE: Qwen3-8B has an internal thinking-mode that burns tokens on a hidden
    reasoning trace before emitting `content`. We disable it via
    chat_template_kwargs.enable_thinking=False, and keep max_tokens >= 600 as a
    safety margin in case the runtime ignores the flag.
    """
    body = json.dumps({
        "model": "local",
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }).encode()
    req = urllib.request.Request(
        f"{LLAMA_URL}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read())
        msg = data["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        if not text:
            # Some Qwen builds emit thinking-only when the prompt looks reflective.
            # As a fallback, take the reasoning_content's final paragraph (cleaned).
            rc = (msg.get("reasoning_content") or "").strip()
            if rc:
                # Pull the LAST quoted/finalized line from the reasoning trace
                lines = [l.strip().strip('"') for l in rc.splitlines() if l.strip()]
                for cand in reversed(lines):
                    if 30 < len(cand) < 400 and not cand.lower().startswith(("first", "let me", "okay", "now", "i need", "wait", "maybe", "check")):
                        text = cand
                        log.info(f"llama: empty content -> recovered from reasoning ({len(text)} chars)")
                        break
        return text
    except Exception as e:
        log.error(f"llama call failed: {e}")
        raise


def _messaging_guide() -> str:
    if not MESSAGING_GUIDE.exists():
        return ""
    return MESSAGING_GUIDE.read_text(encoding="utf-8")


CLASSIFIER_SYSTEM = """You classify a single LinkedIn reply from a prospect into one of these categories:
- interested: shows interest, asks for more info, says "tell me more", agrees to a call
- objection: pushes back with a specific concern, doubt, or comparison
- question: asks a substantive question about us, our product, or our claim
- decline: politely or firmly says no, asks to be removed, "not a fit"
- booked: confirms a meeting time / shares calendar / says "send invite"
- neutral: acknowledges but no clear signal (thanks, hi, k, etc.)

Respond with strict JSON ONLY. Schema:
{"category": "<one_of_above>", "rationale": "<one_sentence>", "extracted": {"meeting_time": null_or_string, "key_objection": null_or_string}}

No prose. No code fences. JSON only."""


def classify_reply(text: str) -> dict:
    if not text or len(text.strip()) < 2:
        return {"category": "neutral", "rationale": "empty/trivial", "extracted": {}}
    try:
        raw = _llama_chat(
            [
                {"role": "system", "content": CLASSIFIER_SYSTEM},
                {"role": "user", "content": text.strip()[:2000]},
            ],
            temperature=0.2,
            max_tokens=200,
        )
        # Strip code fences if model added them despite instructions
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.MULTILINE)
        return json.loads(raw)
    except Exception as e:
        log.warning(f"classify_reply fallback heuristic: {e}")
        return _fallback_classify(text)


def _fallback_classify(text: str) -> dict:
    """Cheap keyword heuristic when LLM is down."""
    t = text.lower()
    if any(p in t for p in ["unsubscribe", "remove me", "not interested", "no thanks", "not a fit", "stop messag"]):
        return {"category": "decline", "rationale": "decline keywords", "extracted": {}}
    if any(p in t for p in ["calendar", "book", "tuesday", "wednesday", "thursday", "10am", "11am", "2pm", "3pm"]):
        return {"category": "booked", "rationale": "scheduling keywords", "extracted": {}}
    if "?" in t and len(t) > 30:
        return {"category": "question", "rationale": "contains question mark", "extracted": {}}
    if any(p in t for p in ["interested", "tell me more", "sounds good", "sure"]):
        return {"category": "interested", "rationale": "interest keywords", "extracted": {}}
    return {"category": "neutral", "rationale": "no signal", "extracted": {}}


# --- Drafters -----------------------------------------------------------------

DRAFT_GUARD = """RULES (non-negotiable):
- Lead with a specific reference to what they just said. Quote a phrase.
- One question max per message.
- No emojis. No "Hope this finds you well". No "I help businesses do X".
- No sales pitch unless this is Msg3 AND they signaled interest.
- ≤600 characters per message. Plain text. No markdown.
- If user is unsure or pushed back, do NOT pitch. Diagnose deeper.
- Sound like a person typing on phone. Lowercase OK. Contractions OK.

OUTPUT FORMAT:
Plain text only. No JSON. No fences. No prefixes like "Here is..."."""


def _company_context() -> str:
    return (
        "Your Brand / SisterProject -- governed multi-agent platform. 10 departments x 10 agents x 6 "
        "capabilities. Shield = 6 safety checks before any agent fires an external action. "
        "Audience: SMB / mid-market who need AI leverage but cannot risk hallucination. "
        "Differentiator vs CrewAI/AutoGen/LangChain: governance + production-grade, not research toy. "
        "SisterProject.yourbrand is the product. Free tier (local Ollama), Pro $29-99/mo, Enterprise $500+."
    )


def draft_msg1(state: dict, persona: str | None = None) -> dict:
    """Draft the post-accept value-bomb message. Returns chunked output for Real Chat Mode."""
    persona = persona or state.get("persona", "business")
    hooks = state.get("hooks", {})
    name = state.get("name", "").split()[0] if state.get("name") else "there"
    role_hint = state.get("headline", "")
    hook_text = hooks.get("specific_post_topic") or hooks.get("recent_signal") or ""

    style_excerpt = _excerpt_for_section("Msg 1", _messaging_guide())[:1500]

    system = (
        "You draft a LinkedIn Msg1 (post-accept value bomb). Style guide below. "
        "Output 2-3 short chunks separated by '---' so the sender can post them as "
        "rapid-fire short messages 30-90s apart (La Growth Machine Real Chat Mode "
        "doubles reply rates).\n\n"
        f"{DRAFT_GUARD}\n\n"
        f"COMPANY: {_company_context()}\n\n"
        f"STYLE GUIDE EXCERPT:\n{style_excerpt}"
    )
    user = (
        f"Prospect: {name}\n"
        f"Headline: {role_hint}\n"
        f"Persona: {persona} (business=ops-leader-buyer-pain | aiml=peer-technical-curiosity)\n"
        f"Hook (topic from their content): {hook_text or '[no specific post — use general persona hook]'}\n\n"
        f"Draft the 2-3 chunk Msg1 now. Plain text. Use '---' between chunks."
    )

    try:
        text = _llama_chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=0.55,
            max_tokens=500,
        )
    except Exception as e:
        return {"text": "", "chunks": [], "rationale": f"draft_failed: {e}", "risk_flags": ["llm_down"]}

    chunks = [c.strip() for c in text.split("---") if c.strip()]
    risk_flags = _risk_check(text, persona)
    return {
        "text": text,
        "chunks": chunks,
        "rationale": f"msg1 value bomb, {len(chunks)} chunks, persona={persona}",
        "risk_flags": risk_flags,
    }


def draft_response(state: dict, reply_text: str, next_slot: str) -> dict:
    """Draft Msg2 (diagnose) or Msg3 (soft invite) in response to a prospect's reply."""
    if next_slot not in {"msg2", "msg3"}:
        raise ValueError(f"next_slot must be msg2 or msg3, got {next_slot}")

    persona = state.get("persona", "business")
    name = state.get("name", "").split()[0] if state.get("name") else "there"
    classification = classify_reply(reply_text)

    section_name = "Msg 2" if next_slot == "msg2" else "Msg 3"
    style_excerpt = _excerpt_for_section(section_name, _messaging_guide())[:1500]

    intent_hint = {
        "interested": "They showed interest. Match energy but DO NOT over-pitch. Ask a sharper question OR invite to call (msg3 only).",
        "objection":  "They pushed back. Validate the objection first, then offer a counterpoint or ask a clarifying question. NO PITCH.",
        "question":   "They asked something substantive. Answer it directly and briefly. Add ONE follow-up question.",
        "decline":    "They declined. Send ONE graceful close: thank them, leave the door open, no follow-ups.",
        "booked":     "They proposed time. Confirm enthusiastically, send Calendly/proposed time, no extra fluff.",
        "neutral":    "Treat as neutral acknowledgement -- send the diagnostic question from the playbook.",
    }.get(classification.get("category", "neutral"))

    system = (
        f"You draft a LinkedIn {section_name} reply that references the prospect's reply directly.\n\n"
        f"{DRAFT_GUARD}\n\n"
        f"COMPANY: {_company_context()}\n\n"
        f"STYLE GUIDE EXCERPT:\n{style_excerpt}\n\n"
        f"INTENT HANDLING: {intent_hint}"
    )
    user = (
        f"Prospect: {name}\n"
        f"Persona: {persona}\n"
        f"Their last reply (verbatim):\n\"\"\"{reply_text.strip()[:1500]}\"\"\"\n"
        f"Classification: {classification.get('category')} -- {classification.get('rationale')}\n\n"
        f"Draft the {section_name} now. Plain text. ≤600 chars. One question max."
    )

    try:
        text = _llama_chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=0.55,
            max_tokens=400,
        )
    except Exception as e:
        return {"text": "", "rationale": f"draft_failed: {e}", "risk_flags": ["llm_down"], "classification": classification}

    risk_flags = _risk_check(text, persona)
    return {
        "text": text.strip(),
        "rationale": f"{next_slot} response to '{classification.get('category')}' reply",
        "classification": classification,
        "risk_flags": risk_flags,
    }


def _risk_check(text: str, persona: str) -> list[str]:
    flags: list[str] = []
    if len(text) > 1800:
        flags.append("too_long")
    if text.count("?") > 1:
        flags.append("multi_question")
    banned_phrases = [
        "i hope this finds you well",
        "i'd love to connect",
        "i help businesses",
        "i help companies",
        "build my network",
        "synergy",
        "let's circle back",
    ]
    tl = text.lower()
    for p in banned_phrases:
        if p in tl:
            flags.append(f"banned_phrase:{p}")
    # emoji density
    emoji_pat = re.compile(r"[\U0001F300-\U0001FAFF\U00002700-\U000027BF]")
    if len(emoji_pat.findall(text)) > 2:
        flags.append("emoji_cluster")
    return flags


def _excerpt_for_section(section_name: str, guide: str) -> str:
    """Pull the section under a heading like '### Msg 2'."""
    if not guide:
        return ""
    pat = re.compile(r"^#{2,4}\s+" + re.escape(section_name) + r".*$", re.MULTILINE | re.IGNORECASE)
    m = pat.search(guide)
    if not m:
        return ""
    start = m.end()
    nxt = re.search(r"^#{2,4}\s+", guide[start:], re.MULTILINE)
    end = start + nxt.start() if nxt else len(guide)
    return guide[start:end].strip()
