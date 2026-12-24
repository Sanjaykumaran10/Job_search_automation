# Phase 5 — Private Telegram notifications

The existing Windows scheduled task can send one plain-text digest at the end
of each run. It remains disabled until you explicitly pair a dedicated bot.
Telegram's ordinary Bot API messages are free within its rate limits. Paid
broadcasts are explicitly disabled. No additional Python packages are needed.

## First-time setup (same Windows account as the scheduled task)

1. Open [BotFather](https://t.me/BotFather) in Telegram, send `/newbot`, choose
   a display name and a unique username ending in `bot`. Keep the token private.
   Use a dedicated bot, not one currently used by another integration or webhook.
2. Open your bot's private chat, then from the repository in PowerShell:

   ```powershell
   .\scripts\windows\initialize-telegram.ps1
   ```

   Enter the bot token at the hidden prompt. The script displays a random
   `/start <code>` command. Send that exact command to your own bot in its
   private chat (not a group or BotFather), then press Enter in PowerShell.
   The script finds the matching private chat and sends one test message.
   It saves the credential only after Telegram acknowledges the test.
   Confirm the message appears on your phone.
3. No scheduled task re-registration is needed. The existing wrapper detects
   the encrypted credential and enables Telegram on its next run.

The bot token is stored via Windows DPAPI in the existing restricted credential
directory under LOCALAPPDATA, not in the repository, command arguments, task
definition or run reports. Child search, verification and import stages do
not receive the token. Keep the token private; if exposed, revoke/rotate it
using BotFather, then run the initialization script with `-Replace`.
To disable delivery, rename the encrypted `telegram.credential.xml` in the
credential directory while the task is not running. Do not share this file.
Never paste bot tokens into a chat with another bot or an assistant.

## What arrives

Each completed orchestration sends one digest with pipeline status, verified
published-posting count, recommended and manual-review counts, and up to six
shortlisted roles with direct supported ATS links when available. Stretch-only
roles are listed before other review roles, after recommended roles. Even a
successful run with no shortlist sends a status message. The results describe
the current run, not necessarily newly discovered jobs or a database-wide
report. Check job requirements before applying. Full reports remain local.

The run summary records `pipeline_status` separately from delivery status.
`accepted` means Telegram acknowledged the send, not a read receipt.
`failed` means a rejection or pre-send failure; `delivery_unknown` means
the message may or may not have reached Telegram. `sending` left after abrupt
termination is similarly ambiguous. There is no automatic resend because
an uncertain send may already have succeeded. If the pipeline succeeded
but notification failed, the runner exits 2 (partial) without rolling back
database writes. Failure before a run summary is created (including a
wrapper credential error, unavailable computer, or network outage) may
result in no notification. Check local task logs for those failures.

Offline tests mock the Telegram API; real pairing and Windows scheduled
delivery must be confirmed on the machine. The setup test message makes
no job-search queries.

References:
- [Telegram bot FAQ and rate limits](https://core.telegram.org/bots/faq)
- [Telegram sendMessage API](https://core.telegram.org/bots/api#sendmessage)
- [Telegram getUpdates API](https://core.telegram.org/bots/api#getupdates)
