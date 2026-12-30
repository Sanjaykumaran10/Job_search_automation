import io
import json
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from discovery import additional_providers as p


def adzuna(id="1", city="Bengaluru", title="Java Developer"):
    return {"id": id, "title": title, "company": {"display_name": "Demo Co"},
            "location": {"display_name": city}, "redirect_url": f"http://www.adzuna.in/jobs/land/ad/{id}?utm_medium=api",
            "created": "2026-12-29", "description": "DO NOT RETAIN THIS DESCRIPTION"}


def remoteok(id="2", location="Worldwide", title="Java Developer"):
    return {"id": id, "position": title, "company": "Demo Co", "location": location,
            "url": f"https://remoteok.com/remote-jobs/{id}", "apply_url": "https://untrusted.example/apply", "description": "not retained"}


def remotive(id=3, location="India", title="Backend Engineer"):
    return {"id": id, "title": title, "company_name": "Demo Co", "candidate_required_location": location,
            "url": f"https://remotive.com/remote-jobs/software-dev/demo-{id}", "publication_date": "2026-12-28"}


class FakeOpener:
    def __init__(self, data=b"{}", error=None):
        self.data, self.error, self.calls = data, error, []
    def open(self, request, timeout):
        self.calls.append((request, timeout))
        if self.error:
            raise self.error
        return io.BytesIO(self.data)


class AdditionalProviderTests(unittest.TestCase):
    def test_endpoints_and_query_limit(self):
        urls = p.adzuna_urls("id", "key", "java developer", (*p.CITIES, "extra"))
        self.assertEqual(len(urls), 3)
        for url, city in zip(urls, p.CITIES):
            self.assertEqual(urlsplit(url).path, "/v1/api/jobs/in/search/1")
            self.assertEqual(parse_qs(urlsplit(url).query)["where"], [city])
            self.assertEqual(parse_qs(urlsplit(url).query)["what"], ["java developer"])
        self.assertEqual(urlsplit(p.REMOTIVE_ENDPOINT).hostname, "remotive.com")
        self.assertEqual(urlsplit(p.REMOTEOK_ENDPOINT).hostname, "remoteok.com")

    def test_one_request_per_source_and_safe_report(self):
        calls = []
        def fetch(url):
            calls.append(url)
            if "adzuna" in url:
                return {"results": [adzuna()]}
            if "remoteok" in url:
                return [{"legal": "notice"}, remoteok()]
            return {"jobs": [remotive()]}
        result = p.run(p.SOURCES, credentials={"ADZUNA_APP_ID": "SECRETID", "ADZUNA_APP_KEY": "SECRETKEY"}, fetch=fetch)
        self.assertEqual(len(calls), 3)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["tavily_credits_used"], 0)
        self.assertEqual(result["possible_cross_source_overlap_groups"], 1)
        for report in result["sources"].values():
            self.assertEqual(report["lead_count"], 1)
            self.assertEqual(report["leads"][0]["status"], "unverified")
            self.assertEqual(report["leads"][0]["baseline_hint"], "not_compared")
        data = json.dumps(result)
        for forbidden in ("SECRETKEY", "SECRETID", "DO NOT RETAIN", "untrusted.example", "not retained"):
            self.assertNotIn(forbidden, data)

    def test_remote_location_and_seniority(self):
        rows = [remoteok("1", "Worldwide"), remoteok("2", "India"), remoteok("3", "United States"),
                remoteok("4", "", "Backend Developer"), remoteok("5", "Worldwide", "Senior Java Engineer"),
                remoteok("6", "Worldwide", "Sales Manager"), remoteok("7", "Except India"), remoteok("8", "Asia")]
        result = p.collect_source("remoteok", [p.REMOTEOK_ENDPOINT], lambda _: rows)
        self.assertEqual(result["lead_count"], 4)
        self.assertEqual(result["counts"]["location_filtered"], 2)
        self.assertEqual(result["counts"]["role_filtered"], 2)
        hints = {x["id"]: x["location_hint"] for x in result["leads"]}
        self.assertEqual(hints["2"], "india_or_worldwide_reported")
        self.assertNotIn("7", hints)
        self.assertEqual(hints["8"], "location_needs_review")

    def test_city_filter_and_dedup(self):
        rows = [adzuna("1"), adzuna("1"), adzuna("2", "Mumbai"), adzuna("3", "Chennai"),
                adzuna("4", "", "Oracle Developer"), adzuna("5", title="Principal Software Engineer")]
        result = p.collect_source("adzuna", [p.ADZUNA_ENDPOINT], lambda _: {"results": rows})
        self.assertEqual(result["lead_count"], 3)
        self.assertEqual(result["counts"]["duplicates_removed"], 1)
        self.assertEqual(result["counts"]["location_filtered"], 1)
        self.assertTrue(result["leads"][0]["portal_url"].startswith("https://www.adzuna.in/"))

    def test_url_allowlist(self):
        for url in ("https://remotive.com@evil.test/a", "https://evil.test/a", "https://remotive.com:8080/a",
                    "http://remotive.com/a", "https://remotive.com/", "https://remotive.com/a?app_key=SECRET", "https://remotive.com/a with space"):
            self.assertIsNone(p.portal_url("remotive", url))
        self.assertIsNotNone(p.portal_url("remotive", "https://remotive.com/remote-jobs/123"))

    def test_missing_credentials_and_independent_failures(self):
        calls = []
        def fetch(url):
            calls.append(url)
            if "remoteok" in url:
                raise p.PilotError("HTTP 429")
            return {"jobs": [remotive()]}
        result = p.run(p.SOURCES, fetch=fetch)
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["sources"]["adzuna"]["status"], "skipped")
        self.assertEqual(result["sources"]["remoteok"]["status"], "failed")
        self.assertEqual(result["sources"]["remotive"]["lead_count"], 1)

    def test_http_and_invalid_payload_no_retry_or_key_leak(self):
        secret_url = "https://api.adzuna.com/test?app_key=secret"
        for code in (302, 403, 429):
            opener = FakeOpener(error=HTTPError(secret_url, code, "secret", {}, None))
            with self.assertRaisesRegex(p.PilotError, f"^HTTP {code}$"):
                p.get_json(secret_url, opener)
            self.assertEqual(len(opener.calls), 1)
        for payload in (b"not json", b"x" * (p.MAX_BODY + 1)):
            with self.assertRaises(p.PilotError):
                p.get_json(secret_url, FakeOpener(payload))
        calls = []
        result = p.collect_source("adzuna", [secret_url] * 3, lambda url: calls.append(url) or {"error": "secret"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("secret", json.dumps(result))

    def test_baseline_overlap_is_hint_not_discard(self):
        result = p.run(("remoteok", "remotive"), baseline={"shortlist": [{"company": "Demo CO", "title": "Java developer"}]},
                       fetch=lambda url: [remoteok()] if "remoteok" in url else {"jobs": [remotive()]})
        self.assertTrue(result["baseline_compared"])
        self.assertEqual(result["sources"]["remoteok"]["lead_count"], 1)
        self.assertEqual(result["sources"]["remoteok"]["leads"][0]["baseline_hint"], "possible_overlap")
        self.assertEqual(result["sources"]["remotive"]["baseline_no_company_title_match_count"], 1)

    def test_caps_and_partial_status(self):
        with patch.object(p, "MAX_ROWS", 4), patch.object(p, "MAX_LEADS", 2):
            result = p.collect_source("remotive", [p.REMOTIVE_ENDPOINT], lambda _: {"jobs": [remotive(i) for i in range(6)]})
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["lead_count"], 2)
        self.assertEqual(result["counts"]["rows_omitted"], 2)
        self.assertEqual(result["counts"]["leads_omitted"], 2)

    def test_response_is_bounded_get(self):
        opener = FakeOpener(b'{"jobs": []}')
        self.assertEqual(p.get_json(p.REMOTIVE_ENDPOINT, opener), {"jobs": []})
        request, timeout = opener.calls[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(timeout, 20)
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertIsNone(p.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test"))

if __name__ == "__main__":
    unittest.main()
