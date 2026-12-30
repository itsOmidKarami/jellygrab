# Telegram Bot

Search, download and watch the queue from a Telegram chat, as you would in Jellyfin.
The bot is part of the sidecar and is off until you give it a token.

It connects out to Telegram and asks for new messages, so you don't need to open a port
or have a public address. The sidecar only has to be able to reach `api.telegram.org`.

## Set it up

### 1. Create the bot

1. In Telegram, open [@BotFather](https://t.me/BotFather) and send `/newbot`.
2. Choose a display name, then a username ending in `bot`.
3. Copy the token it gives you. It looks like `123456789:AAExampleToken`.

Keep the token secret: anyone who has it controls the bot. If it leaks, send `/revoke`
to @BotFather to get a new one.

### 2. Give the token to JellyGrab

Add it to `.env`, and leave the user list empty for now:

```env
TELEGRAM_BOT_TOKEN=123456789:AAExampleToken
TELEGRAM_ALLOWED_USERS=
```

If you have your own compose file, also pass both settings to the `jellygrab` service:

```yaml
    environment:
      TELEGRAM_BOT_TOKEN: ${TELEGRAM_BOT_TOKEN:-}
      TELEGRAM_ALLOWED_USERS: ${TELEGRAM_ALLOWED_USERS:-}
```

Then recreate the sidecar. This clears the download queue, so do it when nothing is
downloading:

```bash
docker compose up -d --no-deps jellygrab
```

### 3. Allow yourself

1. Open your bot in Telegram and send it any message. It answers that it is private and
   tells you your Telegram user ID.
2. Put that number in `.env`:

   ```env
   TELEGRAM_ALLOWED_USERS=123456789
   ```

3. Recreate the sidecar again with the same command.

Send the bot a movie name to check that it works.

## Add or remove users

Anyone can find a Telegram bot, so only the users in `TELEGRAM_ALLOWED_USERS` can use it.
To add someone:

1. Ask them to open the bot and send it a message. It answers with their user ID.
2. Add the ID to the list, separated by a comma:

   ```env
   TELEGRAM_ALLOWED_USERS=123456789,987654321
   ```

3. Recreate the sidecar.

To remove someone, take their ID out of the list and recreate the sidecar.

Use the numeric ID, not a `@username` or phone number; anything else is ignored and logged.
Every allowed user can search, download, and see, cancel and clear all downloads. The bot
only answers in private chats, not in groups.

## Use it

- **Search:** send a title. ✅ marks titles already in your library.
- **Download:** tap a title, then a season for a series, then a quality. A series downloads
  as a whole season, as in the web UI.
- **Queue:** send `/queue` to see progress, cancel downloads or clear finished ones. Tap
  Refresh to update it.

The bot messages you when a download finishes or fails. A season gets one message once all
its episodes are done. If [subtitles](../README.md#subtitles) are on, the message lists the
result for each language. Downloads started in the bot are announced to whoever asked for
them, and downloads started in Jellyfin to every allowed user.

## Troubleshooting

Check the log with `docker logs --tail 50 jellygrab`.

| What you see | What to do |
| --- | --- |
| The bot doesn't answer, and the log has no `jellygrab.telegram` lines | The token isn't reaching the sidecar. Check `.env` and the compose file, then recreate the sidecar. |
| `Telegram rejected TELEGRAM_BOT_TOKEN` | Copy the token from @BotFather again. |
| `can't reach Telegram` | The sidecar can't connect to `api.telegram.org`. Check its internet access. |
| `Conflict` errors | Something else is using the same token. Run one sidecar per bot. |
| "This bot is private" although you added your ID | Check that it's the number the bot shows, and recreate the sidecar. |
| `couldn't message user` | That user has to send the bot a message first, or has blocked it. |
| "This search has expired" | Searches last an hour, or until a restart. Send the title again. |
