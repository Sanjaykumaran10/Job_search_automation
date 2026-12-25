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

    def test_approved_policy_redirect_is_followed_and_enforced(self):
        client = p.Client(10)
        target = "https://ibqbjb.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/robots.txt"
        with patch.object(client, "_request", side_effect=[
                p.RedirectError(302, target), "User-agent: *\nDisallow: /en/sites/Honeywell/job/\n"]) as fetch:
            client.policy()
        self.assertEqual([call.args[0] for call in fetch.call_args_list],
                         [p.ROOT + "/robots.txt", target])
        with self.assertRaisesRegex(p.ProbeError, "disallows"):
            client.get(JOB)

    def test_unapproved_redirects_never_followed(self):
        for location in ["https://evil.example/robots.txt", "http://careers.honeywell.com/robots.txt",
                         p.ROOT + "/login", p.ROOT + "/hcmRestApi/robots.txt",
                         p.ROOT + "/robots.txt?token=secret", p.ROOT + "/en/sites/Honeywell"]:
            client = p.Client(10)
            with patch.object(client, "_request", side_effect=p.RedirectError(302, location)) as fetch:
                with self.assertRaisesRegex(p.ProbeError, "unapproved robots redirect") as exc:
                    client.policy()
            self.assertEqual(fetch.call_count, 1)
            self.assertNotIn("token=secret", str(exc.exception))
            self.assertTrue(client.halted)

    def test_redirect_loop_stops(self):
        client = p.Client(10)
        with patch.object(client, "_request", side_effect=p.RedirectError(302, "/robots.txt")):
            with self.assertRaisesRegex(p.ProbeError, "redirect loop"):
                client.policy()

    def test_redirected_missing_policy_is_not_permission(self):
        client = p.Client(10)
        with patch.object(client, "_request", side_effect=[
                p.RedirectError(302, "/en/sites/Honeywell/robots.txt"), p.ProbeError("HTTP 404")]):
            with self.assertRaisesRegex(p.ProbeError, "404"):
                client.policy()

    def test_reject_non_policy_body(self):
        client = p.Client(10)
        with patch.object(client, "_request", return_value="Please log in"):
            with self.assertRaisesRegex(p.ProbeError, "lacks recognizable"):
                client.policy()

    def test_public_job_redirect_stops(self):
        client = p.Client(10)
        with patch.object(client, "_request", return_value="User-agent: *\nDisallow:\n"):
            client.policy()
        with patch.object(client, "_request", side_effect=p.RedirectError(302, "/login")):
            with self.assertRaisesRegex(p.ProbeError, "public page redirect"):
                client.get(JOB)
        self.assertTrue(client.halted)

    def test_observed_error_handler_actual_404_is_absent_policy(self):
        client = p.Client(10)
        with patch.object(client, "_request", side_effect=[
                p.RedirectError(302, "/errors/404"), p.ProbeError("HTTP 404")]) as fetch:
            self.assertEqual(client.policy(), [])
        self.assertEqual(client.policy_status, "missing_http_404")
        self.assertEqual([call.args[0] for call in fetch.call_args_list],
                         [p.ROOT + "/robots.txt", p.POLICY_NOT_FOUND])

    def test_soft_error_handler_is_not_permission(self):
        for body in ("<html>404</html>", "", "User-agent: *"):
            client = p.Client(10)
            with patch.object(client, "_request", side_effect=[
                    p.RedirectError(302, "/errors/404"), body]):
                with self.assertRaisesRegex(p.ProbeError, "without a confirmed HTTP 404"):
                    client.policy()
            self.assertIsNone(client.robots)

    def test_error_handler_cannot_redirect_again(self):
        client = p.Client(10)
        with patch.object(client, "_request", side_effect=[
                p.RedirectError(302, "/errors/404"), p.RedirectError(302, "/robots.txt")]):
            with self.assertRaisesRegex(p.ProbeError, "redirected again"):
                client.policy()


if __name__ == "__main__":
    unittest.main()
