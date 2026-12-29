# Phase 5 — Private Telegram notifications

The existing Windows scheduled task or cloud runner can send a plain-text digest and CSV at the end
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
published-posting count, recommended and manual-review counts, lifecycle
counts, and up to six new or updated shortlisted roles with direct supported
ATS links when available. Unchanged jobs are excluded from both daily lists;
their count and full history remain available in the private artifacts and
database. When an import/history comparison fails, the digest warns that
the daily shortlist is withheld rather than presenting possible repeats. Even a
successful run with no shortlist sends a status message. Check job
requirements before applying. The attached
`Job_Search_YYYY-MM-DD.csv` includes every New or Updated recommended and
manual-review job from the validated report (including zero changes as a
header-only file). The full shortlist remains in `run-summary.json`.
No-import diagnostic pilots retain their full Unknown-tagged CSV, without a
production notification. Its date is the UTC run-start date. The columns include company,
title, location, minimum experience (blank if unknown), matched skills,
lifecycle tag, decision, review category, reasons and official application link.
Recommended results appear first, prioritizing changes within each decision.
Tags use the latest earlier definitive observation of the exact stored ATS
identity. New means first observed in our history, not necessarily posted
today; Updated means material posting content changed or it reopened;
Existing means the current published posting is unchanged. Unknown means
history was not compared, including pilots. A newly confirmed unavailable
posting is counted separately as Closed in the lifecycle report and is never
included in the actionable CSV. Unseen or inconclusive postings are not closed.
The comparisons run in the same database import transaction, without
additional Tavily credits or a database schema migration. CSV cells from employer data are treated as text and the file
is UTF-8 with BOM for Excel. The file is also preserved alongside the
JSON reports in the private run artifacts.

The run summary records `pipeline_status` separately from delivery status.
`accepted` means Telegram acknowledged the required sends, not a read receipt.
The digest message ID and attachment status/message ID are recorded
separately; if only the attachment fails, overall delivery is `partial` and
the original digest and CSV artifact remain available. An unacknowledged
digest prevents an attachment send. The two requests are spaced apart to
respect private-chat rate limits and paid broadcast remains disabled.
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
no job-search queries. The cloud `check` mode sends a clearly labeled
test message plus a header-only `Job_Search_TEST.csv` with no actual
job data and consumes no Tavily credits.

References:
- [Telegram bot FAQ and rate limits](https://core.telegram.org/bots/faq)
- [Telegram sendMessage API](https://core.telegram.org/bots/api#sendmessage)
- [Telegram sendDocument API](https://core.telegram.org/bots/api#senddocument)
- [Telegram getUpdates API](https://core.telegram.org/bots/api#getupdates)
