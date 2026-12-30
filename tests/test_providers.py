"""Provider contracts are tested using local, synthetic HTTP responses."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from discovery.engine import DEFAULT_PROFILE, Profile, SearchQuery, discover, main
from discovery.providers import BraveSearch, ExaSearch, TavilySearch, SearchFailure

GREENHOUSE_URL = "https://job-boards.greenhouse.io/example-demo/jobs/123"
LEVER_URL = "https://jobs.lever.co/example-demo/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


class FakeOpener:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if self.error:
            raise self.error
        return io.BytesIO(json.dumps(self.payload).encode())


def make_query(scope="greenhouse"):
    return SearchQuery("Backend Engineer", "Bengaluru", scope,
                       "planned role and location query")


def get_request(opener):
    request, timeout = opener.calls[0]
    return request, json.loads(request.data), timeout


class TavilyTests(unittest.TestCase):
    def test_basic_request_and_normalization(self):
        opener = FakeOpener({
            "results": [
                {"url": GREENHOUSE_URL, "title": "Test Engineer", "content": "Synthetic excerpt"},
                None,
            ],
            "usage": {"credits": 1},
        })
        client = TavilySearch("test-key", Profile.load(DEFAULT_PROFILE), opener=opener)
        rows = client(make_query())
        self.assertEqual(rows, [{"url": GREENHOUSE_URL, "title": "Test Engineer",
                                "description": "Synthetic excerpt"}])
        request, body, timeout = get_request(opener)
        self.assertEqual(request.full_url, "https://api.tavily.com/search")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(body["query"], "Backend Engineer Bengaluru job openings careers")
        self.assertEqual(body["search_depth"], "basic")
        self.assertEqual(body["max_results"], 10)
        self.assertEqual(body["country"], "india")
        self.assertEqual(body["language"], "en")
        self.assertEqual(body["time_range"], "week")
        self.assertEqual(body["include_domains"], ["job-boards.greenhouse.io", "boards.greenhouse.io"])
        self.assertFalse(body["auto_parameters"])
        self.assertFalse(body["include_answer"])
        self.assertFalse(body["include_raw_content"])
        self.assertFalse(body["include_images"])
        self.assertNotIn("test-key", json.dumps(body))
        self.assertEqual(timeout, 20)
        self.assertEqual(client.reported_credits, 1)
        self.assertEqual(client.reported_usage_responses, 1)

    def test_web_scope_does_not_limit_domains(self):
        profile = Profile(("Backend Engineer",), ("Remote",), ("web",), country="ZZ")
        body = TavilySearch.parameters(profile, make_query("web"))
        self.assertNotIn("include_domains", body)
        self.assertNotIn("country", body)
        self.assertNotIn("time_range", body)

    def test_quota_status_stops_without_retry(self):
        for status in (401, 422, 429, 432, 433):
            with self.subTest(status=status):
                opener = FakeOpener(error=HTTPError("https://api.tavily.com/search", status, "secret", {}, None))
                client = TavilySearch("test-key", Profile.load(DEFAULT_PROFILE), opener=opener)
                report = discover([make_query(), make_query("lever")], client)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(len(opener.calls), 1)
                self.assertNotIn("secret", json.dumps(report))


class ExaTests(unittest.TestCase):
    def test_lite_request_cap_and_normalization(self):
        opener = FakeOpener({"results": [
            {"title": "Test Backend Engineer", "url": LEVER_URL,
             "highlights": ["First synthetic excerpt.", "Second synthetic excerpt."]},
            {"title": "Another", "url": GREENHOUSE_URL, "text": "Optional returned text"},
        ]})
        profile = Profile(("Backend Engineer",), ("Bengaluru",), ("lever",), result_count=20, freshness="pw")
        client = ExaSearch("test-key", profile, opener=opener)
        rows = client(make_query("lever"))
        self.assertEqual(rows[0]["description"], "First synthetic excerpt. Second synthetic excerpt.")
        self.assertEqual(rows[1]["description"], "Optional returned text")
        request, body, _ = get_request(opener)
        self.assertEqual(request.full_url, "https://api.exa.ai/search")
        self.assertEqual(request.get_header("X-api-key"), "test-key")
        self.assertEqual(body["type"], "lite")
        self.assertEqual(body["numResults"], 10)
        self.assertEqual(body["userLocation"], "IN")
        self.assertEqual(body["includeDomains"], ["jobs.lever.co", "jobs.eu.lever.co"])
        self.assertIn("past week", body["query"])
        self.assertEqual(body["contents"], {"highlights": True, "text": False})
        self.assertNotIn("site:", body["query"])
        self.assertNotIn("test-key", json.dumps(body))

    def test_no_payment_fallback(self):
        opener = FakeOpener(error=HTTPError("https://api.exa.ai/search", 402, "secret", {}, None))
        client = ExaSearch("test-key", Profile.load(DEFAULT_PROFILE), opener=opener)
        with self.assertRaises(SearchFailure) as err:
            client(make_query())
        self.assertTrue(err.exception.halt)
        self.assertEqual(len(opener.calls), 1)

    def test_web_scope_and_null_freshness(self):
        profile = Profile(("Developer",), ("Remote",), ("web",), freshness=None, result_count=5)
        body = ExaSearch.parameters(profile, make_query("web"))
        self.assertEqual(body["numResults"], 5)
        self.assertNotIn("includeDomains", body)
        self.assertNotIn("past", body["query"])


class SharedProviderTests(unittest.TestCase):
    def test_invalid_response_and_empty_results(self):
        for cls in (TavilySearch, ExaSearch):
            with self.subTest(provider=cls.NAME):
                profile = Profile.load(DEFAULT_PROFILE)
                self.assertEqual(cls("key", profile, opener=FakeOpener({"results": []}))(make_query()), [])
                for payload in ({}, {"results": "bad"}, {"error": "redact me"}, {"detail": {"error": "redact me"}}):
                    client = cls("key", profile, opener=FakeOpener(payload))
                    with self.assertRaises(SearchFailure) as err:
                        client(make_query())
                    self.assertNotIn("redact me", str(err.exception))

    def test_all_provider_keys_required_and_no_automatic_selection(self):
        for cls in (TavilySearch, ExaSearch, BraveSearch):
            with self.subTest(provider=cls.NAME):
                with self.assertRaisesRegex(ValueError, cls.KEY_ENV):
                    cls("", Profile.load(DEFAULT_PROFILE))
        with patch.dict(os.environ, {"EXA_API_KEY": "fake-key"}, clear=True), patch("sys.stderr", new=io.StringIO()) as stderr:
            self.assertEqual(main(["--max-queries", "1"]), 1)
            self.assertIn("TAVILY_API_KEY", stderr.getvalue())

    def test_default_and_explicit_selection_dry_run(self):
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / "dry.json"
            for args, expected in [([], "tavily"), (["--provider", "exa"], "exa"),
                                   (["--provider", "brave"], "brave")]:
                with self.subTest(provider=expected):
                    self.assertEqual(main(args + ["--dry-run", "--max-queries", "1", "--output", str(output)]), 0)
                    report = json.loads(output.read_text())
                    self.assertEqual(report["search_provider"], expected)
                    self.assertEqual(report["queries_planned"], 1)
                    self.assertEqual(report["next_query_offset"], 1)
                    self.assertIn("provider_parameters", report["queries"][0])

    def test_profile_provider_default_and_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "profile.json"
            raw = json.loads(DEFAULT_PROFILE.read_text())
            del raw["search_provider"]
            p.write_text(json.dumps(raw))
            self.assertEqual(Profile.load(p).search_provider, "tavily")
            p.write_text(json.dumps({**raw, "search_provider": "exa"}))
            self.assertEqual(Profile.load(p).search_provider, "exa")
            p.write_text(json.dumps({**raw, "search_provider": "bad"}))
            with self.assertRaises(ValueError):
                Profile.load(p)

    def test_cli_live_tavily_mocked_request_and_report(self):
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / "live.json"
            fake = FakeOpener({"results": [{"url": GREENHOUSE_URL, "title": "Test engineer", "content": "Synthetic"}],
                               "usage": {"credits": 1}})
            with patch.dict(os.environ, {"TAVILY_API_KEY": "fake-key"}, clear=True), patch("discovery.providers.build_opener", return_value=fake):
                self.assertEqual(main(["--max-queries", "1", "--output", str(output)]), 0)
            report = json.loads(output.read_text())
            self.assertEqual(report["mode"], "live")
            self.assertEqual(report["search_provider"], "tavily")
            self.assertEqual(report["candidate_count"], 1)
            self.assertEqual(report["estimated_search_credits"], 1)
            self.assertEqual(report["provider_reported_credits"], 1)
            self.assertEqual(report["provider_usage_responses"], 1)
            self.assertEqual(report["search_requests"][0]["provider_parameters"]["search_depth"], "basic")
            self.assertEqual(report["candidates"][0]["verification_status"], "unverified")
            self.assertNotIn("fake-key", json.dumps(report))
            self.assertEqual(len(fake.calls), 1)

    def test_cli_exa_uses_only_selected_provider(self):
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / "exa.json"
            fake = FakeOpener({"results": [{"url": GREENHOUSE_URL, "title": "Test engineer", "highlights": ["Synthetic"]}]})
            env = {"TAVILY_API_KEY": "unused-key", "EXA_API_KEY": "selected-key"}
            with patch.dict(os.environ, env, clear=True), patch("discovery.providers.build_opener", return_value=fake):
                self.assertEqual(main(["--provider", "exa", "--max-queries", "1", "--output", str(output)]), 0)
            report = json.loads(output.read_text())
            self.assertEqual(report["search_provider"], "exa")
            self.assertEqual(report["candidate_count"], 1)
            self.assertNotIn("estimated_search_credits", report)
            self.assertNotIn("selected-key", json.dumps(report))
            self.assertEqual(len(fake.calls), 1)
            request, body, _ = get_request(fake)
            self.assertEqual(request.full_url, "https://api.exa.ai/search")
            self.assertEqual(request.get_header("X-api-key"), "selected-key")
            self.assertEqual(body["type"], "lite")


if __name__ == "__main__":
    unittest.main()
