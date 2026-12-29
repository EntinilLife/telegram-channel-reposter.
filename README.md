# Telegram Channel Native Reposter

A small webhook-based Telegram bot that forwards channel posts with Telegram's native **Forwarded from** attribution. It uses Telegram Bot API `forwardMessage`; it does not copy post text or re-upload media.

## Setup

1. Create a bot with @BotFather and keep its token private.
2. Add the bot as an administrator to every source channel (with permission to read posts) and to the destination channel (with permission to post).
3. Set Render environment variables:
   - `TELEGRAM_BOT_TOKEN`: token from BotFather.
   - `TELEGRAM_WEBHOOK_SECRET`: a random secret token (1–256 chars; letters, digits, underscore, hyphen).
   - `SOURCE_CHANNEL_IDS`: comma-separated numeric channel IDs, e.g. `-1001234567890,-1009876543210`.
   - `DESTINATION_CHANNEL_ID`: destination channel ID, e.g. `-1001234567890`.
   - `PUBLIC_BASE_URL`: service URL, e.g. `https://telegram-channel-reposter.onrender.com`.
4. Deploy the service. On startup it registers the Telegram webhook automatically.

## Notes

- Source posts must be visible to the bot; add it as a channel administrator.
- Destination bot permissions must include posting messages.
- The Bot API's native forward preserves Telegram's forward attribution and media.
- Telegram-protected content / channels with content protection may not be forwardable.
- Render's free web services can spin down when idle; webhook delivery can be delayed while the service wakes. For continuous low-latency operation, use an always-on paid worker or another always-on host.
