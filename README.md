# YouTube Daily Analytics Report

Runs daily at **9:15 AM NPT (`03:30 UTC`)** via GitHub Actions and emails a visual HTML report to the configured recipient.

## What It Includes
- Live views (`+Δ` vs previous run), watch time, net subscribers, likes, comments, shares
- Per-video 10-bucket retention bar chart + steepest drop-off timestamp + low-retention trim zone
- Top 5 audience countries with flags & `%` share
- New viewer comments since the previous run

## GitHub Secrets Required
Add these under **Settings → Secrets and variables → Actions**:
- `YT_TOKEN_ND_EXPLAINS` — base64-encoded OAuth token pickle
- `YT_TOKEN_SOULBOUND_STUDIO` — base64-encoded OAuth token pickle
- `YT_TOKEN_RENUS_DIVINE_DIARY` — base64-encoded OAuth token pickle
- `YT_TOKEN_SIMPLY_EXPLAINED_3D` — base64-encoded OAuth token pickle
- `SMTP_USERNAME` — sender Gmail address
- `SMTP_PASSWORD` — 16-character Gmail App Password
- `NOTIFY_EMAIL_TO` — recipient email address
