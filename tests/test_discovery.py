import io
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from discovery.engine import (
    BraveSearch, DEFAULT_PROFILE, Profile, SearchFailure, SearchQuery,
    discover, generate_queries, parse_candidate, select_queries, main,
)

UUID = "12345678-abcd-4def-9876-abcdef123456"


def result(url, title="Backend Engineer", description="Build REST APIs"):
    return {"url": url, "title": title, "description": description}


def query(scope="web", text="query 1", role="Backend Engineer"):
    return SearchQuery(role, "Bengaluru", scope, text)


class QueryTests(unittest.TestCase):
    def test_full_plan_unique_and_rotates(self):
        p = Profile.load(DEFAULT_PROFILE)
        full = generate_queries(p)
        self.assertEqual(len(full), len(p.roles) * len(p.locations) * len(p.scopes))
        self.assertEqual(len(set(q.text for q in full)), len(full))
        first, offset = select_queries(p, 0)
        second, _ = select_queries(p, offset)
        self.assertEqual(len(first), p.max_queries)
        self.assertEqual(set(q.scope for q in first), set(p.scopes))
        self.assertEqual(set(q.role for q in first), set(p.roles))
        self.assertEqual(set(q.location for q in first), set(p.locations))
        self.assertFalse(set(first) & set(second))

    def test_rotation_wraps(self):
        p = Profile(("x",), ("y",), ("web", "ashby"), max_queries=2)
        queries, offset = select_queries(p, 1)
        self.assertEqual([q.scope for q in queries], ["ashby", "web"])
        self.assertEqual(offset, 1)

    def test_invalid_config(self):
        raw = json.loads(DEFAULT_PROFILE.read_text())
        for key, value in [("max_queries", 0), ("result_count", 21),
                           ("roles", []), ("scopes", ["unknown"]), ("freshness", "unknown"),
                           ("country", "india"), ("max_queries", True)]:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as d:
                p = Path(d) / "p.json"
                p.write_text(json.dumps({**raw, key: value}))
                with self.assertRaises(ValueError):
                    Profile.load(p)


class CandidateTests(unittest.TestCase):
    def test_greenhouse_aliases_deduplicate(self):
        a = parse_candidate(result("https://boards.greenhouse.io/sample/jobs/123?gh_src=ad"), query())
        b = parse_candidate(result("https://job-boards.greenhouse.io/sample/jobs/123/apply/"), query())
        self.assertEqual(a.key, b.key)
        self.assertEqual(a.source_url, "https://job-boards.greenhouse.io/sample/jobs/123")
        self.assertEqual(a.verification_status, "unverified")

    def test_lever_ashby_board_and_ids(self):
        for host, expected in [("jobs.lever.co", "lever"), ("jobs.eu.lever.co", "lever_eu"),
                               ("jobs.ashbyhq.com", "ashby")]:
            with self.subTest(host=host):
                c = parse_candidate(result(f"https://{host}/new-company/{UUID}/apply?utm_source=x"), query())
                self.assertEqual((c.provider, c.board, c.external_job_id), (expected, "new-company", UUID))
                self.assertNotIn("/apply", c.source_url)

    def test_same_id_on_different_boards_not_merged(self):
        a = parse_candidate(result("https://boards.greenhouse.io/a/jobs/42"), query())
        b = parse_candidate(result("https://boards.greenhouse.io/b/jobs/42"), query())
        self.assertNotEqual(a.key, b.key)

    def test_generic_url_keeps_job_id_strips_tracking(self):
        c = parse_candidate(result("https://careers.example.org/jobs/detail?jobId=2&utm_medium=ad#form"), query())
        self.assertEqual(c.provider, "web")
        self.assertEqual(c.source_url, "https://careers.example.org/jobs/detail?jobId=2")
        self.assertIsNone(c.board)
        self.assertIsNone(c.external_job_id)

    def test_generic_custom_role(self):
        c = parse_candidate(result("https://careers.example.org/jobs/2", "Product Manager"), query(role="Product Manager"))
        self.assertIsNotNone(c)

    def test_reject_board_homepage_offscope_and_untrusted_urls(self):
        urls = [
            "https://jobs.lever.co/company",
            "https://job-boards.greenhouse.io/company/jobs/invalid",
            "https://jobs.ashbyhq.com/company/invalid",
            "https://example.org/blog/software-engineer",
            "javascript:alert(1)",
            "https://user:pass@jobs.lever.co/company/" + UUID,
            "https://jobs.lever.co:999/company/" + UUID,
            "https://jobs.lever.co/../" + UUID,
        ]
        for url in urls:
            with self.subTest(url=url):
                self.assertIsNone(parse_candidate(result(url), query()))
        self.assertIsNone(parse_candidate(result("https://careers.example.org/jobs/2"), query("lever")))

    def test_empty_title_and_html_cleanup(self):
        self.assertIsNone(parse_candidate(result("https://boards.greenhouse.io/a/jobs/1", ""), query()))
        c = parse_candidate(result("https://boards.greenhouse.io/a/jobs/1", "<b>Backend</b> &amp; APIs"), query())
        self.assertEqual(c.title_hint, "Backend & APIs")


class ReportTests(unittest.TestCase):
    def test_duplicates_and_provenance(self):
        queries = [query(text="first"), query(text="second")]
        data = [
            result("https://boards.greenhouse.io/a/jobs/1?utm_source=x"),
            result("https://jobs.lever.co/a"),
            result("https://jobs.ashbyhq.com/another/" + UUID),
        ]
        report = discover(queries, lambda q: data if q.text == "first" else [data[0]])
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["raw_results"], 4)
        self.assertEqual(report["candidate_count"], 2)
        self.assertEqual(report["duplicates_removed"], 1)
        self.assertEqual(report["rejected_results"], 1)
        self.assertEqual(report["candidates"][0]["matched_queries"], ["first", "second"])
        self.assertTrue(all(c["verification_status"] == "unverified" for c in report["candidates"]))

    def test_partial_error_and_quota_halt(self):
        qs = [query(text=str(i)) for i in range(5)]
        def search(q):
            if q.text == "1":
                raise SearchFailure("timeout")
            if q.text == "3":
                raise SearchFailure("HTTP 429", halt=True)
            return []
        report = discover(qs, search)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["queries_attempted"], 4)
        self.assertEqual(report["queries_completed"], 2)
        self.assertEqual(len(report["errors"]), 2)

    def test_all_failed(self):
        def search(_):
            raise SearchFailure("HTTP 401", halt=True)
        report = discover([query(), query()], search)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["queries_attempted"], 1)

    def test_empty_is_success_not_fake_candidates(self):
        report = discover([query()], lambda _: [])
        self.assertEqual(report["status"], "success")
        self.assertEqual(report["candidates"], [])


class ProviderTests(unittest.TestCase):
    def test_brave_request_parameters_and_response(self):
        class Opener:
            def open(self, req, timeout):
                self.request = req
                self.timeout = timeout
                return io.BytesIO(json.dumps({"web": {"results": [result("https://example.org/jobs/1"), 7]}}).encode())
        opener = Opener()
        profile = Profile.load(DEFAULT_PROFILE)
        client = BraveSearch("test-key", profile, opener=opener)
        self.assertEqual(len(client(query())), 1)
        params = parse_qs(urlsplit(opener.request.full_url).query)
        self.assertEqual(params["q"], ["query 1"])
        self.assertEqual(params["count"], [str(profile.result_count)])
        self.assertEqual(params["freshness"], ["pw"])
        self.assertEqual(params["country"], ["IN"])
        self.assertEqual(opener.request.get_header("X-subscription-token"), "test-key")
        self.assertNotIn("test-key", opener.request.full_url)

    def test_http_and_network_errors(self):
        for error, halt in [(HTTPError("https://example.org", 401, "secret", {}, None), True),
                            (HTTPError("https://example.org", 429, "secret", {}, None), True),
                            (HTTPError("https://example.org", 503, "secret", {}, None), False),
                            (URLError("secret"), False)]:
            class Opener:
                def open(self, *args, **kwargs):
                    raise error
            with self.subTest(error=error):
                client = BraveSearch("test-key", Profile.load(DEFAULT_PROFILE), opener=Opener())
                with self.assertRaises(SearchFailure) as ctx:
                    client(query())
                self.assertEqual(ctx.exception.halt, halt)
                self.assertNotIn("secret", str(ctx.exception))

    def test_bad_payload(self):
        for payload in [b"html", b"[]", b'{"web":{"results":"bad"}}', b'{"error":"bad"}']:
            class Opener:
                def open(self, *args, **kwargs):
                    return io.BytesIO(payload)
            client = BraveSearch("test-key", Profile.load(DEFAULT_PROFILE), opener=Opener())
            with self.assertRaises(SearchFailure):
                client(query())

    def test_missing_api_key(self):
        with self.assertRaises(ValueError):
            BraveSearch("", Profile.load(DEFAULT_PROFILE))

    def test_cli_demo_is_explicit_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / "demo.json"
            self.assertEqual(main(["--demo", "--output", str(output)]), 0)
            report = json.loads(output.read_text())
            self.assertEqual(report["mode"], "demo")
            self.assertIn("Synthetic", report["notice"])
            self.assertEqual(report["candidate_count"], 4)
            self.assertGreater(report["duplicates_removed"], 0)
            self.assertEqual(len(report["candidates"][0]["observed_urls"]), 2)

    def test_cli_dry_run_without_network(self):
        with tempfile.TemporaryDirectory() as d:
            output = Path(d) / "report.json"
            self.assertEqual(main(["--dry-run", "--output", str(output)]), 0)
            report = json.loads(output.read_text())
            self.assertEqual(report["status"], "dry_run")
            self.assertEqual(report["queries_planned"], 12)


if __name__ == "__main__":
    unittest.main()
