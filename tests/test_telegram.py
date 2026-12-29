"""Offline tests: no bot credentials or live requests."""
import io
import csv
from email import policy
from email.parser import BytesParser
import json
import os
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from notifications import telegram
from automation import runner

TOKEN = "123:" + "x" * 35
CODE = "0123456789ab"


def update(chat_id, kind="private", sender_id=None, text="/start " + CODE):
    return {"message": {"text": text, "chat": {"id": chat_id, "type": kind},
                        "from": {"id": chat_id if sender_id is None else sender_id, "is_bot": False}}}


class TelegramTests(unittest.TestCase):
    def client(self, response):
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(response).encode())
        return telegram.TelegramClient(TOKEN, opener=opener), opener

    def test_pair_only_exact_private_sender(self):
        client, opener = self.client({"ok": True, "result": [
            update(-100, "group"), update(55, sender_id=56),
            update(77, text="/start wrong"), update(123)]})
        self.assertEqual(client.pair(CODE), 123)
        req = opener.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/getUpdates"))

    def test_pair_ambiguous_rejected(self):
        client, _ = self.client({"ok": True, "result": [update(123), update(456)]})
        with self.assertRaises(telegram.TelegramError):
            client.pair(CODE)

    def test_send_is_free_and_bound_to_chat(self):
        client, opener = self.client({"ok": True, "result": {"message_id": 9, "chat": {"id": 123}}})
        self.assertEqual(client.send(123, "test"), 9)
        req = opener.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/sendMessage"))
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data), {"chat_id": 123, "text": "test",
                                      "allow_paid_broadcast": False, "link_preview_options": {"is_disabled": True}})

    def test_csv_all_rows_order_fields_and_spreadsheet_safety(self):
        entries = [{"board": "company", "title": f"Review {n}", "decision": "review",
                    "review_category": "stretch_only", "locations": ["Bengaluru", "Karnātaka"],
                    "minimum_experience_years": 2.0, "matched_skills": ["Java", "SQL"],
                    "reasons": ["2 years, stretch"], "source_url": "https://jobs.lever.co/company/example"}
                   for n in range(31)]
        entries.extend([{"company": 'Company, "Inc"', "title": "Engineer", "decision": "recommended", "tag": "new",
                         "minimum_experience_years": 0.0, "matched_skills": ["Python"],
                         "source_url": "https://jobs.ashbyhq.com/company/example"},
                        {"title": "  =HYPERLINK(\"evil\")", "decision": "recommended",
                         "company": "+formula", "reasons": ["\t@unsafe"], "source_url": "https://evil.example/job"},
                        {"title": "Third", "decision": "recommended"},
                        {"title": "Fourth", "decision": "recommended"},
                        {"title": "Excluded", "decision": "filtered"}])
        data = telegram.format_csv({"shortlist": entries})
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 35)
        self.assertEqual([r["Recommendation status"] for r in rows[:4]], ["recommended"] * 4)
        self.assertEqual(rows[0]["Company"], 'Company, "Inc"')
        self.assertEqual(rows[0]["Required experience (years)"], "0.0")
        self.assertEqual(rows[0]["Tag"], "New")
        self.assertEqual(rows[1]["Company"], "'+formula")
        self.assertTrue(rows[1]["Job title"].startswith("'="))
        self.assertEqual(rows[1]["Review reasons"], "'@unsafe")
        self.assertEqual(rows[1]["Application link"], "")
        self.assertEqual(rows[1]["Required experience (years)"], "")
        self.assertEqual(rows[1]["Tag"], "Unknown")
        self.assertEqual(rows[4]["Location"], "Bengaluru, Karnātaka")
        self.assertEqual(rows[4]["Matched skills"], "Java, SQL")
        self.assertEqual(rows[-1]["Review reasons"], "2 years, stretch")
        empty = list(csv.reader(io.StringIO(telegram.format_csv({"shortlist": []}).decode("utf-8-sig"))))
        self.assertEqual(empty, [list(telegram.CSV_COLUMNS)])

    def test_lifecycle_digest_and_csv_omit_unchanged_jobs(self):
        entries = [{"board": "example", "title": "Repeat role", "decision": "recommended", "tag": "existing"},
                   {"board": "example", "title": "New role", "decision": "review", "tag": "new"},
                   {"board": "example", "title": "Changed role", "decision": "recommended", "tag": "updated"}]
        report = {"status": "success", "shortlist": entries,
                  "lifecycle": {"status": "complete", "newly_closed": 1},
                  "reports": {"shortlist_csv": "Job_Search_2026-12-25.csv"},
                  "stages": {"import": "completed"}}
        digest = telegram.format_digest(report)
        self.assertIn("New: 1 | Updated: 1 | Existing: 1", digest)
        self.assertIn("New | Manual review", digest)
        self.assertIn("Updated | Recommended", digest)
        self.assertIn("Previously published jobs now unavailable: 1", digest)
        self.assertNotIn("Repeat role", digest)
        self.assertNotIn("more in the daily CSV report", digest)
        self.assertIn("Existing: 1 (excluded)", digest)
        rows = list(csv.DictReader(io.StringIO(telegram.format_csv(report).decode("utf-8-sig"))))
        self.assertEqual({r["Tag"] for r in rows}, {"New", "Updated"})
        self.assertEqual({r["Job title"] for r in rows}, {"New role", "Changed role"})
        self.assertEqual(len(report["shortlist"]), 3)

    def test_unchanged_only_day_has_no_daily_rows(self):
        report = {"status": "success", "stages": {"import": "completed"},
                  "lifecycle": {"status": "complete"},
                  "shortlist": [{"title": "Repeat role", "decision": "recommended", "tag": "existing"}]}
        self.assertEqual(telegram.daily_shortlist_entries(report), [])
        self.assertEqual(list(csv.DictReader(io.StringIO(telegram.format_csv(report).decode("utf-8-sig")))), [])
        digest = telegram.format_digest(report)
        self.assertIn("No new or updated shortlisted jobs", digest)
        self.assertNotIn("Repeat role", digest)
        self.assertNotIn("more in", digest)

    def test_missing_history_withholds_daily_list_but_pilot_keeps_diagnostics(self):
        entries = [{"title": "Possibly repeated role", "decision": "review", "tag": "unknown"}]
        report = {"status": "partial", "stages": {"import": "completed"},
                  "lifecycle": {"status": "unavailable"}, "shortlist": entries}
        self.assertEqual(telegram.daily_shortlist_entries(report), [])
        self.assertIn("Daily shortlist withheld", telegram.format_digest(report))
        self.assertNotIn("Possibly repeated role", telegram.format_digest(report))
        pilot = {**report, "stages": {"import": "skipped"}, "lifecycle": {"status": "not_checked"}}
        self.assertEqual(telegram.daily_shortlist_entries(pilot), entries)
        self.assertEqual(len(list(csv.DictReader(io.StringIO(telegram.format_csv(pilot).decode("utf-8-sig"))))), 1)

    def test_document_upload_multipart_free_and_exact_bytes(self):
        client, opener = self.client({"ok": True, "result": {"message_id": 10, "chat": {"id": 123},
                                        "document": {"file_id": "dummy-file"}}})
        data = telegram.format_csv({"shortlist": []})
        self.assertEqual(client.send_document(123, "Job_Search_2026-12-25.csv", data), 10)
        req = opener.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/sendDocument"))
        self.assertEqual(req.get_method(), "POST")
        msg = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {req.get_header('Content-type')}\r\nMIME-Version: 1.0\r\n\r\n".encode() + req.data)
        parts = {part.get_param("name", header="content-disposition"): part for part in msg.iter_parts()}
        self.assertEqual(parts["allow_paid_broadcast"].get_payload(decode=True), b"false")
        self.assertEqual(parts["chat_id"].get_payload(decode=True), b"123")
        self.assertEqual(parts["document"].get_filename(), "Job_Search_2026-12-25.csv")
        self.assertEqual(parts["document"].get_payload(decode=True), data)

    def test_document_rejections_are_bounded_and_not_retried(self):
        client, opener = self.client({"ok": True, "result": {"message_id": 10, "chat": {"id": 123}}})
        for filename, data in [("../private.csv", b"x"), ("Job_Search_TEST.csv", b""),
                               ("Job_Search_TEST.csv", b"x" * (telegram.MAX_CSV_BYTES + 1))]:
            with self.assertRaises(telegram.TelegramError):
                client.send_document(123, filename, data)
        opener.open.assert_not_called()
        with self.assertRaises(telegram.TelegramError) as exc:
            client.send_document(123, "Job_Search_TEST.csv", b"header")
        self.assertEqual(exc.exception.outcome, "delivery_unknown")
        opener.open.assert_called_once()
        opener.reset_mock()
        opener.open.side_effect = URLError(TOKEN)
        with self.assertRaises(telegram.TelegramError) as exc:
            client.send_document(123, "Job_Search_TEST.csv", b"header")
        self.assertEqual(exc.exception.outcome, "delivery_unknown")
        self.assertNotIn(TOKEN, str(exc.exception))
        opener.open.assert_called_once()

    def test_csv_check_mode_uses_empty_test_file(self):
        with patch.object(telegram, "credentials", return_value=(TOKEN, 123)), \
             patch.object(telegram, "TelegramClient") as factory, patch.object(telegram.time, "sleep") as sleep, \
             patch("sys.stdout", new=io.StringIO()):
            client = factory.return_value
            client.send.return_value = 9
            client.send_document.return_value = 10
            self.assertEqual(telegram.main(["--test-report"]), 0)
            client.send.assert_called_once()
            client.send_document.assert_called_once_with(123, "Job_Search_TEST.csv", telegram.format_csv({"shortlist": []}))
            sleep.assert_called_once_with(1.1)

    def test_rejection_and_ambiguous_response_never_leak_secret(self):
        for error, outcome in [(HTTPError("https://api.telegram.org/bot"+TOKEN, 429, TOKEN, {}, None), "failed"),
                               (URLError(TOKEN), "delivery_unknown")]:
            client, opener = self.client({})
            opener.open.side_effect = error
            with self.assertRaises(telegram.TelegramError) as exc:
                client.send(123, "test")
            self.assertEqual(exc.exception.outcome, outcome)
            self.assertNotIn(TOKEN, str(exc.exception))
            self.assertEqual(opener.open.call_count, 1)

    def test_wrong_chat_acknowledgement_unknown(self):
        client, _ = self.client({"ok": True, "result": {"message_id": 9, "chat": {"id": 456}}})
        with self.assertRaises(telegram.TelegramError) as exc:
            client.send(123, "test")
        self.assertEqual(exc.exception.outcome, "delivery_unknown")

    def test_bad_chat_or_token_preflight(self):
        for value in ("-100", "abc", "0", True, 2**63):
            with self.assertRaises(telegram.TelegramError):
                telegram.private_chat_id(value)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(telegram.TelegramError):
                telegram.credentials()

    def test_empty_and_failure_digests(self):
        report = {"status": "success", "verification": {"verification_counts": {"published": 19},
                  "decision_counts": {"review": 0}}, "stages": {"import": "completed"}}
        text = telegram.format_digest(report)
        self.assertIn("Published postings: 19", text)
        self.assertIn("No shortlisted jobs in this run", text)
        self.assertIn("Run needs attention", telegram.format_digest({"status": "failed"}))

    def test_shortlist_sort_bounds_and_trusted_links(self):
        entries = [{"title": "Stretch " + "😀"*200, "board": "company", "decision": "review",
                    "review_category": "stretch_only", "locations": ["Bengaluru"], 
                    "source_url": "https://jobs.lever.co/company/example", "reasons": ["2 years"]}]*10
        entries.append({"title": "Verified", "decision": "recommended", "source_url": "https://evil.example/job"})
        digest = telegram.format_digest({"status": "success", "shortlist": entries, "stages": {"import": "completed"}})
        self.assertIn("not necessarily new", digest)
        self.assertLess(digest.index("Recommended — Verified"), digest.index("Stretch review"))
        self.assertIn("https://jobs.lever.co/company/example", digest)
        self.assertNotIn("evil.example", digest)
        self.assertLessEqual(telegram.units(digest), telegram.MAX_TEXT_UNITS)
        self.assertIn("more in your local run report", digest)
        attached = telegram.format_digest({"status": "success", "shortlist": entries,
                                           "reports": {"shortlist_csv": "Job_Search_2026-12-25.csv"}})
        self.assertIn("more in the daily CSV report (attachment follows)", attached)
        self.assertLessEqual(telegram.units(attached), telegram.MAX_TEXT_UNITS)

    def test_combined_source_coverage_digest(self):
        report = {"status": "partial", "stages": {"import": "completed"},
                  "company_discovery": {"boards_completed": 19, "boards_planned": 20,
                                        "connector_pending": 5, "candidate_count": 24,
                                        "candidate_limit_reached": True},
                  "discovery": {"candidate_count": 29},
                  "verification": {"verification_counts": {"published": 40},
                                   "decision_counts": {"review": 2}, "duplicates_removed": 6}}
        digest = telegram.format_digest(report)
        for phrase in ("Company boards completed: 19/20", "Pending connectors: 5",
                       "Company candidate cap reached", "Web search candidates: 29",
                       "Duplicate candidates removed: 6", "Run needs attention"):
            self.assertIn(phrase, digest)

    def test_child_environment_excludes_telegram_credentials(self):
        with patch.dict(os.environ, {telegram.TOKEN_ENV: TOKEN, telegram.CHAT_ENV: "123"}, clear=True):
            with patch("automation.runner.subprocess.run") as run:
                runner.run_module("discovery.engine", [])
        env = run.call_args.kwargs["env"]
        self.assertNotIn(telegram.TOKEN_ENV, env)
        self.assertNotIn(telegram.CHAT_ENV, env)
