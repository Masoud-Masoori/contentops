"""Official X API poster — drop-in replacement for cdp_posters.post_x.

Why this exists
───────────────
@yourbrand was suspended 2026-05-24 and again 2026-05-26 because every post
was driven by browser automation (CDP / Playwright). Even with the heavily
engineered HUMAN-MIMICKING FLOW v2 + pre-post health probe in cdp_posters,
X's bot classifier keeps catching the puppeteer fingerprint over time.

The official X API has none of those problems:
  * X *issued* you the tokens, so requests are explicitly authorized.
  * No DOM scraping, no CDP, no Chromium fingerprint.
  * No suspension risk for *using* the API correctly.
  * Free-tier limits (500 posts/month as of 2026) are 10x what we need.

Contract
────────
Same shape as cdp_posters.post_x:
    post_x_api(text: str, video: Path | None = None) -> dict[str, Any]
        return {
            "platform": "x",
            "url": "<tweet permalink>",
            "tweet_id": "<id>",
            "status": "posted" | "verify_failed" | "needs_relogin" | "rate_limited",
            "submit_method": "x_api_v2",
            "posted_at": "<iso>",
            ...
        }

So the publisher can call x_api.post_x_api or cdp_posters.post_x without
caring which one is used — the response shape matches.

Auth
────
Reads from .\\.env (loaded lazily):
    TWITTER_API_KEY            = consumer key (Project → App → "Keys & Tokens")
    TWITTER_API_SECRET         = consumer secret
    TWITTER_ACCESS_TOKEN       = user access token (must be from @yourbrand login)
    TWITTER_ACCESS_SECRET      = user access secret
    TWITTER_BEARER_TOKEN       = OPTIONAL — only for read-only v2 queries

All four user-context tokens are required to POST. App must have
**Read AND Write** permission BEFORE the access tokens were generated —
if you flipped perms later, regenerate the tokens.

Failure modes
─────────────
401 Unauthorized       → status="needs_relogin"; operator regenerates keys
403 Forbidden          → status="verify_failed"; X policy block on content
429 Rate Limit         → status="rate_limited" (publisher's cap ladder already
                         protects us, but surface honestly)
Network / other        → status="failed"; raise so publisher's exception path
                         logs with verify_hint
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("contentops.social.x_api")


# ── .env loader ─────────────────────────────────────────────────────────────
def _load_env() -> None:
    """Lazy-load .env values into os.environ so this module works whether
    or not the caller already loaded them. Safe to call repeatedly."""
    if os.environ.get("_CONTENTOPS_ENV_LOADED"):
        return
    env_path = Path(__file__).resolve().parents[2] / ".env"
    if not env_path.exists():
        log.warning(f".env not found at {env_path}; x_api will fail when called")
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        # Don't clobber values the caller explicitly set
        if k and k not in os.environ:
            os.environ[k] = v
    os.environ["_CONTENTOPS_ENV_LOADED"] = "1"


def _required_creds() -> tuple[str, str, str, str]:
    """Return (api_key, api_secret, access_token, access_secret).
    Raises RuntimeError with a clear setup hint if any is missing."""
    _load_env()
    missing = []
    creds = []
    for name in ("TWITTER_API_KEY", "TWITTER_API_SECRET",
                 "TWITTER_ACCESS_TOKEN", "TWITTER_ACCESS_SECRET"):
        v = (os.environ.get(name) or "").strip()
        if not v:
            missing.append(name)
        creds.append(v)
    if missing:
        raise RuntimeError(
            f"X API creds missing: {', '.join(missing)}. "
            f"See ./\operator-bridge\\x-api-setup-2026-05-28.md for the 6-step setup."
        )
    return tuple(creds)  # type: ignore[return-value]


# ── Public health check ─────────────────────────────────────────────────────
def health_check() -> dict[str, Any]:
    """Verify the API credentials work. Use before relying on x_api in
    production dispatch. Returns:
        {"ok": True,  "username": "@yourbrand", "user_id": "...",
         "followers": 42, "posts": 4}
        {"ok": False, "reason": "...", "hint": "..."}
    """
    try:
        api_key, api_secret, access_token, access_secret = _required_creds()
    except RuntimeError as ex:
        return {"ok": False, "reason": "creds_missing", "hint": str(ex)}
    try:
        import tweepy
    except ImportError:
        return {"ok": False, "reason": "tweepy_missing",
                "hint": "pip install tweepy>=4.14"}
    try:
        client = tweepy.Client(
            consumer_key=api_key, consumer_secret=api_secret,
            access_token=access_token, access_token_secret=access_secret,
        )
        me = client.get_me(user_fields=["public_metrics", "verified"])
        if not me or not me.data:
            return {"ok": False, "reason": "no_user_data",
                    "hint": "get_me returned empty — credentials may be revoked"}
        d = me.data
        m = d.public_metrics or {}
        return {
            "ok": True,
            "username": f"@{d.username}",
            "user_id": str(d.id),
            "display_name": d.name,
            "followers": m.get("followers_count"),
            "posts": m.get("tweet_count"),
            "verified": bool(getattr(d, "verified", False)),
        }
    except tweepy.errors.Unauthorized as ex:
        return {"ok": False, "reason": "unauthorized",
                "hint": f"401 — keys invalid/expired/wrong-account. {ex}"}
    except tweepy.errors.Forbidden as ex:
        return {"ok": False, "reason": "forbidden",
                "hint": f"403 — App likely missing Read+Write perms. {ex}"}
    except Exception as ex:
        return {"ok": False, "reason": type(ex).__name__,
                "hint": str(ex)[:300]}


# ── Posting ─────────────────────────────────────────────────────────────────
def post_x_api(text: str, video: Path | None = None) -> dict[str, Any]:
    """Post a tweet via the official X API. Drop-in replacement for
    cdp_posters.post_x(text, video)."""
    if len(text) > 280:
        # X's actual limit is 280 (post_x's 270 was conservative for
        # the CDP path because typed chars sometimes duplicated).
        text = text[:277] + "..."

    try:
        api_key, api_secret, access_token, access_secret = _required_creds()
    except RuntimeError as ex:
        log.error(f"X API: {ex}")
        return {"platform": "x", "url": "https://x.com/yourbrand",
                "status": "needs_relogin",
                "hint": str(ex),
                "posted_at": datetime.now(timezone.utc).isoformat()}

    try:
        import tweepy
    except ImportError:
        return {"platform": "x", "url": "https://x.com/yourbrand",
                "status": "failed",
                "error": "tweepy not installed",
                "hint": "pip install tweepy>=4.14",
                "posted_at": datetime.now(timezone.utc).isoformat()}

    # v2 client for the post itself
    client = tweepy.Client(
        consumer_key=api_key, consumer_secret=api_secret,
        access_token=access_token, access_token_secret=access_secret,
    )

    # If video: upload via v1.1 chunked API, get media_id, attach to v2 post
    media_ids: list[str] = []
    if video and video.exists():
        log.info(f"X API: uploading video {video.name} ({video.stat().st_size} bytes)")
        try:
            auth_v1 = tweepy.OAuth1UserHandler(
                api_key, api_secret, access_token, access_secret,
            )
            api_v1 = tweepy.API(auth_v1)
            # media_category=tweet_video forces chunked upload + transcode wait.
            # tweepy.API.media_upload handles the chunking + STATUS polling.
            media = api_v1.media_upload(
                filename=str(video),
                media_category="tweet_video",
                chunked=True,
                wait_for_async_finalize=True,
            )
            media_ids.append(media.media_id_string)
            log.info(f"X API: video upload complete, media_id={media.media_id_string}")
        except tweepy.errors.Unauthorized as ex:
            return {"platform": "x", "url": "https://x.com/yourbrand",
                    "status": "needs_relogin",
                    "error": f"401 on media upload: {ex}",
                    "hint": "Media upload returned 401 — regenerate access tokens.",
                    "posted_at": datetime.now(timezone.utc).isoformat()}
        except tweepy.errors.Forbidden as ex:
            return {"platform": "x", "url": "https://x.com/yourbrand",
                    "status": "verify_failed",
                    "error": f"403 on media upload: {ex}",
                    "hint": "Media upload forbidden — App may lack media-upload scope or video format unsupported.",
                    "posted_at": datetime.now(timezone.utc).isoformat()}
        except Exception as ex:
            log.error(f"X API: video upload failed: {type(ex).__name__}: {ex}")
            return {"platform": "x", "url": "https://x.com/yourbrand",
                    "status": "failed",
                    "error": f"{type(ex).__name__}: {ex}",
                    "hint": "Video upload exception — see error field.",
                    "posted_at": datetime.now(timezone.utc).isoformat()}

    # Create the tweet
    try:
        kwargs: dict[str, Any] = {"text": text}
        if media_ids:
            kwargs["media_ids"] = media_ids
        resp = client.create_tweet(**kwargs)
    except tweepy.errors.Unauthorized as ex:
        return {"platform": "x", "url": "https://x.com/yourbrand",
                "status": "needs_relogin",
                "error": str(ex)[:300],
                "hint": "401 on create_tweet — regenerate access tokens at developer.x.com.",
                "posted_at": datetime.now(timezone.utc).isoformat()}
    except tweepy.errors.Forbidden as ex:
        return {"platform": "x", "url": "https://x.com/yourbrand",
                "status": "verify_failed",
                "error": str(ex)[:300],
                "hint": "403 — content policy block OR App not approved for write OR duplicate tweet.",
                "posted_at": datetime.now(timezone.utc).isoformat()}
    except tweepy.errors.TooManyRequests as ex:
        return {"platform": "x", "url": "https://x.com/yourbrand",
                "status": "rate_limited",
                "error": str(ex)[:300],
                "hint": "429 — wait window from headers; cap ladder will back off.",
                "posted_at": datetime.now(timezone.utc).isoformat()}
    except Exception as ex:
        return {"platform": "x", "url": "https://x.com/yourbrand",
                "status": "failed",
                "error": f"{type(ex).__name__}: {ex}",
                "hint": "create_tweet exception — see error field.",
                "posted_at": datetime.now(timezone.utc).isoformat()}

    tweet_id = resp.data.get("id") if resp and resp.data else "unknown"
    # Username from auth context — for permalink we don't strictly need it
    # but caller-friendly: fetch once + cache via env-var.
    username = os.environ.get("X_USERNAME_CACHE", "yourbrand")
    tweet_url = f"https://x.com/{username}/status/{tweet_id}"
    log.info(f"X API: posted tweet_id={tweet_id} url={tweet_url}")
    return {
        "platform": "x",
        "url": tweet_url,
        "tweet_id": str(tweet_id),
        "status": "posted",
        "submit_method": "x_api_v2",
        "posted_at": datetime.now(timezone.utc).isoformat(),
        "media_ids": media_ids,
    }
