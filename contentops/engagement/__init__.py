"""ContentOps engagement subsystem — draft-and-approve workflow.

Per CLAUDE.md global rules (NEVER OVERRIDE):
  - Never auto-follow / auto-unfollow  (#1 ban trigger on every platform)
  - Never auto-send DMs                 (never)
  - Reply to critical comment: 🟠 explicit-approve
  - Reply to positive comment:  🟡 draft-then-proceed

So everything here writes DRAFTS that the operator approves via the
dashboard. Nothing in this module sends user-facing messages without a
human in the loop.

Architecture
============

1. scan_comments.py — for each of our recent posts (post_log entries),
   pull the comment thread via CDP. Output JSON per post:
     data/engagement_drafts/comments/<platform>/<post_id>.json

2. draft_replies.py — for each unreplied comment, ask Gemini for a
   brand-aligned reply (Hormozi soul). Write to:
     data/engagement_drafts/queue/<date>.json
   Each entry: {comment_id, original_comment, draft_reply, platform,
                post_url, tone, confidence, requires_explicit_approve}

3. find_targets.py — for each niche, scan high-signal accounts that
   engage with our content + adjacent content. Output a follow-list
   the operator can review and manually click Follow on (we DO NOT
   auto-click follow):
     data/engagement_drafts/follow_suggestions/<date>.json

4. dashboard_chip.py — emits a "N replies pending review" chip to the
   task-control dashboard so the operator sees pending engagement at
   a glance.

5. post_approved.py — when the operator approves a draft via the
   dashboard, this fires the actual reply via cdp_posters. Reads the
   approval queue and processes only items marked approved=true.

Current status: SKELETON ONLY. Implementations land in the next session
unless otherwise instructed.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DRAFTS_DIR = ROOT / "data" / "engagement_drafts"
COMMENTS_DIR = DRAFTS_DIR / "comments"
QUEUE_DIR = DRAFTS_DIR / "queue"
FOLLOW_DIR = DRAFTS_DIR / "follow_suggestions"

for d in (DRAFTS_DIR, COMMENTS_DIR, QUEUE_DIR, FOLLOW_DIR):
    d.mkdir(parents=True, exist_ok=True)

__all__ = ["DRAFTS_DIR", "COMMENTS_DIR", "QUEUE_DIR", "FOLLOW_DIR"]
