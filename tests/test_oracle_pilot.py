import json
import unittest
from unittest.mock import patch

from discovery import oracle_pilot as p

JOB = p.ROOT + "/en/sites/Honeywell/job/123"
MAP = p.ROOT + "/sitemap-jobPostings.xml"
DATA = {"@type": "JobPosting", "title": "Software Engr I", "description": "<p>Java, SQL</p>",
        "jobLocation": {"address": {"addressLocality": "Bengaluru", "addressCountry": "IN"}},
        "url": JOB}
HTML = '<script type="application/ld+json">' + json.dumps(DATA) + '</script>'


class FakeClient:
    def __init__(self, pages, policy=None, limit=10):
        self.pages = pages
        self.maps = policy or []
        self.attempts = 0
        self.limit = limit
        self.halted = False
        self.urls = []

    def policy(self):
        self.attempts += 1
        return self.maps

    def get(self, url):
        self.attempts += 1
        self.urls.append(url)
        result = self.pages[url]
        if isinstance(result, Exception):
            raise result
        return result


class PilotTests(unittest.TestCase):
    def test_only_public_same_host_paths(self):
        self.assertEqual(p.allowed_url("/en/sites/Honeywell/job/123/?foo=bar"), JOB)
        for url in ["https://evil.example/en/sites/Honeywell/job/123",
                    "https://careers.honeywell.com.evil.example/en/sites/Honeywell/job/123",
                    "https://careers.honeywell.com@evil.example/en/sites/Honeywell/job/123",
                    p.ROOT + "/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                    p.ROOT + "/en/sites/Honeywell/job/%31", "http://careers.honeywell.com/sitemap.xml"]:
            self.assertIsNone(p.allowed_url(url))

    def test_listing_discovery_and_deduplication(self):
        fake = FakeClient({p.LISTING: f'<a href="{JOB}">Job</a><a href="{JOB}/">Again</a>', JOB: HTML})
        report = p.probe(fake)
        self.assertEqual(report["status"], "sample_confirmed")
        self.assertEqual(report["job_links_found"], 1)
        self.assertEqual(report["sampled_jobs"][0]["locations"], ["Bengaluru, IN"])
        self.assertEqual(report["requests_attempted"], 3)

    def test_sitemap_discovery(self):
        fake = FakeClient({p.LISTING: "<html></html>", MAP: f'<urlset><url><loc>{JOB}</loc></url></urlset>',
                           JOB: HTML}, [MAP])
        self.assertEqual(p.probe(fake)["structured_jobs_found"], 1)

    def test_no_links_inconclusive(self):
        report = p.probe(FakeClient({p.LISTING: "<html>Loading...</html>"}))
        self.assertEqual(report["status"], "inconclusive")
        self.assertEqual(report["job_links_found"], 0)

    def test_ambiguous_and_mismatched_data(self):
        self.assertEqual(p.job_summary(p.parse_page(HTML + HTML), JOB)["status"],
                         "structured_data_unconfirmed")
        self.assertEqual(p.job_summary(p.parse_page(HTML.replace(JOB, JOB + "4")), JOB)["status"],
                         "identity_mismatch")

    def test_xml_rejects_dtd(self):
        with self.assertRaises(p.ProbeError):
            p.parse_sitemap('<!DOCTYPE x [<!ENTITY a "bad">]><urlset/>')

    def test_request_budget(self):
        fake = FakeClient({p.LISTING: f'<a href="{JOB}">Job</a>'}, limit=2)
        report = p.probe(fake)
        self.assertEqual(report["requests_attempted"], 2)
        self.assertEqual(report["status"], "inconclusive")

    def test_robots_failure_stops(self):
        fake = FakeClient({})
        with patch.object(fake, "policy", side_effect=p.ProbeError("HTTP 403")):
            report = p.probe(fake)
        self.assertEqual(report["status"], "inconclusive")
        self.assertFalse(fake.urls)

    def test_robots_wildcard_disallow(self):
        client = p.Client(10)
        with patch.object(client, "_request", return_value="User-agent: *\nDisallow: /en/sites/*/job/\n"):
            client.policy()
        with self.assertRaisesRegex(p.ProbeError, "disallows"):
            client.get(JOB)

    def test_robots_normal_disallow(self):
        client = p.Client(10)
        with patch.object(client, "_request", return_value="User-agent: *\nDisallow: /en/sites/\n"):
            client.policy()
        with self.assertRaisesRegex(p.ProbeError, "disallows"):
            client.get(JOB)


if __name__ == "__main__":
    unittest.main()
