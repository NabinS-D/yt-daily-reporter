# YouTube Daily Analytics Report

Runs daily at **9:15 AM NPT (`03:30 UTC`)** (started by cron-job.org) via GitHub Actions and emails a visual HTML report to the configured recipient.

## What It Includes
- **Do this today:** at most 3 tasks (broken login, channel running out of videos, schedule gap, follow-up to a winner, unanswered comments)
- **Winners:** new videos with 2x or more of their own channel's normal views, and older videos picking up again
- **New comments and replies** on any video (replies: newest 300 threads per channel), marked answered or not
- **One line per video:** the newest 5 per channel with views, new views and how they compare to normal

"Normal" is the middle view count of the channel's other Shorts (or long videos) that are 3 to 90 days old.

The daily report never changes a video. Title, description and tag changes only happen in the manual
"Auto-Repackage" workflow, which is a preview unless you untick "Dry run".

## GitHub Secrets Required
Add these under **Settings → Secrets and variables → Actions**:
- `YT_TOKEN_ND_EXPLAINS` — base64-encoded OAuth token pickle
- `YT_TOKEN_SOULBOUND_STUDIO` — base64-encoded OAuth token pickle
- `YT_TOKEN_RENUS_DIVINE_DIARY` — base64-encoded OAuth token pickle
- `YT_TOKEN_SIMPLY_EXPLAINED_3D` — base64-encoded OAuth token pickle
- `SMTP_USERNAME` — sender Gmail address
- `SMTP_PASSWORD` — 16-character Gmail App Password
- `NOTIFY_EMAIL_TO` — recipient email address
