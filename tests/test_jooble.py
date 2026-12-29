import datetime
import io
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from discovery import jooble
from discovery.engine import SearchQuery
from discovery.providers import SearchFailure
from notifications.telegram import format_digest
from test_providers import FakeOpener, GREENHOUSE_URL


class JoobleTests(unittest.TestCase):
    def test_daily_plan_rotates_across_six_roles_and_four_locations(self):
        first = jooble.query_plan(datetime.date(2026, 12, 29))
        second = jooble.query_plan(datetime.date(2026, 12, 30))
        self.assertEqual(len(first), 12)
        self.assertEqual(len(second), 12)
        self.assertEqual(len({q.role for q in first + second}), 6)
        self.assertEqual({q.location for q in first}, set(jooble.LOCATIONS))
        self.assertIn("remote", jooble.parameters(first[3])["keywords"])
        self.assertEqual(jooble.parameters(first[0])["ResultOnPage"], 15)

    def test_post_to_india_api_and_cap_response(self):
        opener = FakeOpener({"jobs": [{"id": n} for n in range(30)]})
        client = jooble.JoobleSearch("test-key", opener=opener)
        rows = client(jooble.query_plan()[0])
        request, timeout = opener.calls[0]
        self.assertEqual(request.full_url, "https://in.jooble.org/api/test-key")
        self.assertEqual(request.get_method(), "POST")
        self.assertNotIn("test-key", request.data.decode())
        self.assertEqual(len(rows), 15)
        self.assertEqual(timeout, 20)

    def test_portal_links_are_never_verified_and_ats_links_are_canonical(self):
        rows = [
            {"id": 1, "link": "https://in.jooble.org/jdp/1?ref=a", "title": "Java Developer", "company": "Example"},
            {"id": 1, "link": "https://in.jooble.org/jdp/1?ref=b", "title": "Java Developer"},
            {"id": 6, "link": "https://in.jooble.org/jdp/1?ref=c", "title": "Java Developer"},
            {"id": 2, "link": GREENHOUSE_URL + "?utm_source=jooble", "title": "Java Developer"},
            {"id": 3, "link": GREENHOUSE_URL, "title": "Java Developer"},
            {"id": 4, "link": "https://evil.test/jobs/1", "title": "Java Developer"},
            {"id": 5, "link": "https://in.jooble.org@evil.test/jdp/5", "title": "Java Developer"},
            {"id": 7, "link": "http://in.jooble.org/jdp/7", "title": "Java Developer"},
        ]
        result = jooble.collect(lambda _: rows, jooble.query_plan()[:1])
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["lead_count"], 1)
        self.assertEqual(result["unverified_leads"][0]["status"], "unverified")
        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["candidates"][0]["source_url"], GREENHOUSE_URL)
        self.assertEqual(result["duplicates_removed"], 3)
        self.assertEqual(result["rejected_results"], 3)
        self.assertEqual(result["tavily_credits_used"], 0)

    def test_quota_error_stops_and_never_leaks_key(self):
        secret = "test-key"
        for status in (403, 429, 302):
            with self.subTest(status=status):
                opener = FakeOpener(error=HTTPError(jooble.ENDPOINT + secret, status, secret, {}, None))
                result = jooble.collect(jooble.JoobleSearch(secret, opener=opener), jooble.query_plan())
                self.assertEqual(result["status"], "failed")
                self.assertEqual(len(opener.calls), 1)
                self.assertNotIn(secret, json.dumps(result))

    def test_query_and_official_candidate_caps(self):
        rows = [{"id": n, "link": f"https://job-boards.greenhouse.io/demo/jobs/{n}", "title": "Software Engineer"}
                for n in range(1, 25)]
        result = jooble.collect(lambda _: rows, jooble.query_plan() * 2)
        self.assertEqual(result["queries_attempted"], 12)
        self.assertEqual(result["candidate_count"], jooble.MAX_OFFICIAL_CANDIDATES)
        self.assertEqual(result["status"], "partial")

    def test_portal_queue_not_in_user_shortlist(self):
        report = {"status": "success", "stages": {"import": "completed"}, "shortlist": [],
                  "jooble": {"status": "success", "queries_planned": 12, "queries_completed": 12,
                             "candidate_count": 0, "lead_count": 2, "unverified_leads": [
                                 {"title": "DO NOT SHOW", "url": "https://in.jooble.org/jdp/1"}]}}
        digest = format_digest(report)
        self.assertIn("Jooble portal leads: 2", digest)
        self.assertNotIn("DO NOT SHOW", digest)
        self.assertNotIn("https://in.jooble.org/jdp/1", digest)


if __name__ == "__main__":
    unittest.main()
