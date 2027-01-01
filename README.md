# YouTube Daily Analytics Report

Runs daily at **9:15 AM NPT (`03:30 UTC`)** (started by cron-job.org) via GitHub Actions and emails a visual HTML report to the configured recipient.

## What It Includes
- Whole-channel views, watch time and net subscribers for 28 days, plus new views since the last report
- Upload queue per channel, including gaps in the schedule
- Broken channel logins, in the subject line and at the top
- Per-video 10-bucket retention bar chart + steepest drop-off timestamp + low-retention trim zone
- Top 5 audience countries with flags & `%` share
- New viewer comments and replies on any video (replies: newest 300 threads per channel)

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
