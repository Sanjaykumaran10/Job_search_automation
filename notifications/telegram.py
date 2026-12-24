"""Send one plain-text job-search digest to a paired private Telegram chat."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import urlsplit

TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
CHAT_ENV = "TELEGRAM_CHAT_ID"
MAX_TEXT_UNITS = 3500
MAX_RESULTS = 6
MAX_RESPONSE = 2 * 1024 * 1024


class TelegramError(Exception):
    def __init__(self, message: str, *, outcome: str = "failed"):
        super().__init__(message)
        self.outcome = outcome


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def token_from_env() -> str:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not re.fullmatch(r"[0-9]{1,20}:[A-Za-z0-9_-]{20,100}", token):
        raise TelegramError(f"Missing or invalid {TOKEN_ENV}")
    return token


def private_chat_id(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise TelegramError("Invalid private Telegram chat ID")
    raw = str(value)
    if not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) > 2**63 - 1:
        raise TelegramError("Only a positive numeric private Telegram chat ID is supported")
    return int(raw)


def credentials() -> tuple[str, int]:
    return token_from_env(), private_chat_id(os.environ.get(CHAT_ENV))


class TelegramClient:
    def __init__(self, token: str, *, opener=None):
        if not re.fullmatch(r"[0-9]{1,20}:[A-Za-z0-9_-]{20,100}", token):
            raise TelegramError("Invalid bot token")
        self.token = token
        self.opener = opener or build_opener(NoRedirect())

    def request(self, method: str, payload: dict):
        if method not in ("getUpdates", "sendMessage"):
            raise TelegramError("Unsupported Telegram API operation")
        outbound = method == "sendMessage"
        # Never log the URL: Telegram embeds the secret token in its path.
        url = "https://api.telegram.org/bot" + self.token + "/" + method
        req = Request(url, data=json.dumps(payload).encode("utf-8"), method="POST",
                      headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=20) as response:
                data = response.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise TelegramError("Telegram response exceeded the size limit",
                                    outcome="delivery_unknown" if outbound else "failed")
            doc = json.loads(data)
        except HTTPError as exc:
            # 4xx (including 429) is a rejected request; a server error or
            # redirect is ambiguous for outbound delivery. Do not auto-retry.
            status = exc.code
            raise TelegramError(f"Telegram HTTP status {status}",
                                outcome="failed" if 400 <= status < 500 or not outbound else "delivery_unknown") from None
        except (URLError, OSError, TimeoutError, ValueError):
            raise TelegramError("Telegram connection or response failed",
                                outcome="delivery_unknown" if outbound else "failed") from None
        if not isinstance(doc, dict) or doc.get("ok") is not True or "result" not in doc:
            code = doc.get("error_code") if isinstance(doc, dict) else None
            explicit_rejection = isinstance(doc, dict) and doc.get("ok") is False and type(code) is int and 400 <= code < 500
            raise TelegramError(f"Telegram API rejected the request ({code})" if explicit_rejection else "Unexpected Telegram API response",
                                outcome="failed" if explicit_rejection or not outbound else "delivery_unknown")
        return doc["result"]

    def pair(self, code: str) -> int:
        if not re.fullmatch(r"[a-f0-9]{12}", code):
            raise TelegramError("Invalid pairing code")
        updates = self.request("getUpdates", {"timeout": 0, "limit": 100, "allowed_updates": ["message"]})
        if not isinstance(updates, list):
            raise TelegramError("Unexpected Telegram updates response")
        ids = set()
        for update in updates:
            msg = update.get("message") if isinstance(update, dict) else None
            if not isinstance(msg, dict) or msg.get("text") != "/start " + code:
                continue
            chat = msg.get("chat")
            sender = msg.get("from")
            if not isinstance(chat, dict) or chat.get("type") != "private" or not isinstance(sender, dict):
                continue
            try:
                chat_id = private_chat_id(chat.get("id"))
            except TelegramError:
                continue
            if sender.get("id") == chat_id and sender.get("is_bot") is False:
                ids.add(chat_id)
        if len(ids) != 1:
            raise TelegramError("Pairing code not found in exactly one private chat; send the code to your own bot and retry")
        return ids.pop()

    def send(self, chat_id: int, text: str) -> int:
        chat_id = private_chat_id(chat_id)
        if not text or len(text.encode("utf-16-le")) // 2 > MAX_TEXT_UNITS:
            raise TelegramError("Digest text outside allowed size")
        result = self.request("sendMessage", {"chat_id": chat_id, "text": text,
                              "link_preview_options": {"is_disabled": True},
                              "allow_paid_broadcast": False})
        if (not isinstance(result, dict) or type(result.get("message_id")) is not int
                or not isinstance(result.get("chat"), dict) or result["chat"].get("id") != chat_id):
            raise TelegramError("Telegram acknowledgement could not be verified", outcome="delivery_unknown")
        return result["message_id"]


def units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def clean(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.encode("utf-8", "replace").decode("utf-8").split())[:limit]


def job_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 600 or any(c.isspace() for c in value):
        return ""
    try:
        url = urlsplit(value)
        trusted = {"job-boards.greenhouse.io", "boards.greenhouse.io",
                   "jobs.lever.co", "jobs.eu.lever.co", "jobs.ashbyhq.com"}
        if url.scheme == "https" and url.hostname in trusted and not url.username and not url.password and url.port in (None,443):
            return value
    except ValueError:
        pass
    return ""


def format_digest(report: dict) -> str:
    # Only show verified roles in the current run's shortlist. Never claim
    # they are new jobs or that a manual-review role is a confirmed match.
    status = report.get("status")
    status = status if status in ("success", "partial", "failed", "interrupted") else "unknown"
    lines = ["Job Search Automation", f"Run status: {status.upper()}"]
    verification = report.get("verification")
    stages = report.get("stages")
    stages = stages if isinstance(stages, dict) else {}
    company = report.get("company_discovery")
    if isinstance(company, dict):
        lines += [f"Company boards completed: {company.get('boards_completed', 0)}/{company.get('boards_planned', 0)}",
                  f"Company candidates: {company.get('candidate_count', 0)} | Pending connectors: {company.get('connector_pending', 0)}"]
        if company.get("candidate_limit_reached") is True:
            lines.append("Company candidate cap reached; some listings were not verified.")
        web = report.get("discovery")
        if isinstance(web, dict):
            lines.append(f"Web search candidates: {web.get('candidate_count', 0)}")
    if isinstance(verification, dict):
        counts = verification.get("verification_counts", {})
        decisions = verification.get("decision_counts", {})
        counts = counts if isinstance(counts, dict) else {}
        decisions = decisions if isinstance(decisions, dict) else {}
        lines += [f"Published postings: {counts.get('published', 0)}",
                  f"Recommended: {decisions.get('recommended', 0)} | Review: {decisions.get('review', 0)}"]
        if isinstance(company, dict):
            lines.append(f"Duplicate candidates removed: {verification.get('duplicates_removed', 0)}")
    if stages.get("import") not in ("completed", "skipped"):
        lines.append("Database import did not complete. Check local logs.")
    if status != "success":
        lines.append("Run needs attention. Check the local report.")
    entries = report.get("shortlist")
    entries = entries if isinstance(entries, list) else []
    entries = [j for j in entries if isinstance(j, dict) and j.get("decision") in ("recommended", "review")]
    priority = {"stretch_only": 0, "stretch_and_uncertain": 1, "uncertain": 2}
    entries.sort(key=lambda j: (j["decision"] != "recommended", priority.get(j.get("review_category"), 3)))
    if not entries:
        lines.append("No shortlisted jobs in this run." if isinstance(verification, dict) else "No verified shortlist available.")
    else:
        lines.append("Shortlist from this run (not necessarily new):")
    shown = 0
    for job in entries[:MAX_RESULTS]:
        tag = "Recommended" if job["decision"] == "recommended" else (
            "Stretch review" if job.get("review_category") == "stretch_only" else "Manual review")
        name = clean(job.get("board"), 80)
        title = clean(job.get("title"), 130)
        locations = job.get("locations")
        location = clean(", ".join(x for x in locations if isinstance(x,str)), 110) if isinstance(locations, list) else ""
        reasons = job.get("reasons")
        reason = clean("; ".join(x for x in reasons if isinstance(x,str)), 150) if isinstance(reasons, list) else ""
        link = job_url(job.get("source_url"))
        block = ["", f"{shown + 1}. {tag} — {title}", f"{name} | {location}"]
        if reason and job["decision"] == "review":
            block.append(reason)
        if link:
            block.append(link)
        if units("\n".join(lines + block)) > MAX_TEXT_UNITS - 160:
            break
        lines += block
        shown += 1
    if len(entries) > shown:
        lines.append(f"\n{len(entries) - shown} more in your local run report.")
    lines.append("\nReview official job requirements before applying.")
    return "\n".join(lines)


def send_digest(report: dict) -> int:
    token, chat_id = credentials()
    return TelegramClient(token).send(chat_id, format_digest(report))


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--pair-code", help="find the matching private /start command")
    modes.add_argument("--test-message", action="store_true", help="send one test message to the paired private chat")
    opts = parser.parse_args(args)
    try:
        if opts.pair_code:
            print(TelegramClient(token_from_env()).pair(opts.pair_code))
        else:
            token, chat_id = credentials()
            message_id = TelegramClient(token).send(chat_id, "Job Search Automation connected. This is a test notification.")
            print(f"Telegram accepted test message (message ID {message_id}).")
        return 0
    except TelegramError as exc:
        print(f"Telegram error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
