"""Offline tests based on the publicly observed RedCloud role-card fields.

Synthetic markup deliberately excludes personal data and is not a live page.
"""
from dataclasses import asdict
import io
from email.message import Message
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from automation import runner
from automation.runner import expand_direct_profile, include_remote, site_leads, direct_report
from discovery.direct_careers import SITES, extract_listings, fetch, parse_application, scan
from discovery.engine import Profile, SearchQuery, generate_queries, parse_candidate
from discovery.providers import TavilySearch
from notifications.telegram import format_csv, job_url
from persistence.importer import prepare
from verification.ats import ATSClient
from verification.direct import DirectClient
from verification.engine import identity, verify_candidates
from verification.matching import MatchProfile, role_fit

SITE = SITES[0]
SOFTWARE = SITE.application_url("software-developer")
PLSQL = SITE.application_url("plsql-developer")
HTML = """<html><body><h2>Open positions</h2>
<article><h3>Software Developer</h3><p>Experience: 1 to 3 years</p>
<div>Chennai (OMR)</div><span>Full time</span>
<p>Java / .NET, JavaScript, SQL and Git</p>
<a href="/career-portal?role=software-developer">Apply now</a></article>
<article><h3>PL/SQL Developer</h3><p>Experience: 1 to 4 years</p>
<div>Chennai (OMR)</div><span>Full time</span>
<p>Oracle packages, procedures and SQL tuning</p>
<a href="/career-portal?role=plsql-developer">Apply now</a></article>
<a href="/career-portal">Register interest</a></body></html>"""
PROFILE = MatchProfile(1.7, 0.5, ("Bengaluru", "Chennai"), "IN", True, ("Java", "SQL", "Oracle"), ())


class DirectCareerTests(unittest.TestCase):
    def test_exact_roles_and_matching(self):
        roles = extract_listings(HTML, SITE)
        self.assertEqual({r.application_url for r in roles}, {SOFTWARE, PLSQL})
        report = scan(lambda site: HTML)
        self.assertEqual(report["candidate_count"], 2)
        calls = []
        def get(site):
            calls.append(site)
            return HTML
        result = verify_candidates(report["candidates"], PROFILE, ATSClient(1),
                                   direct_client=DirectClient(get))
        self.assertEqual(result["verification_counts"], {"published": 2})
        self.assertEqual(result["decision_counts"], {"review": 2})
        self.assertEqual(result["ats_requests_attempted"], 0)
        self.assertEqual(result["direct_sites_rechecked"], 1)
        self.assertEqual(calls, [SITE])
        for job in result["jobs"]:
            self.assertEqual(job["minimum_experience_years"], 1)
            self.assertEqual(job["location_fit"], "match")
            self.assertEqual(job["role_fit"], "match")
            self.assertIsNone(job["posting"]["published_at"])
            self.assertEqual(job["source_url"], job["posting"]["application_url"])
        payload = prepare(result)
        self.assertEqual(len(payload["jobs"]), 2)
        self.assertTrue(all(r["provider"] == "direct" for r in payload["jobs"]))
        shortlist = [{"company": r["posting"]["company_name"], "title": r["posting"]["title"],
                      "locations": r["posting"]["locations"], "decision": "review", "source_url": r["source_url"]}
                     for r in payload["jobs"]]
        csv = format_csv({"shortlist": shortlist}).decode("utf-8-sig")
        self.assertIn(SOFTWARE, csv)
        self.assertIn(PLSQL, csv)

    def test_closed_and_generic_links_never_create_postings(self):
        with self.assertRaises(ValueError):
            extract_listings('<h3>Join our team</h3><a href="/career-portal">Apply</a>', SITE)
        closed = HTML.replace("Experience: 1 to 3 years", "Position closed")
        self.assertEqual([r.slug for r in extract_listings(closed, SITE)], ["plsql-developer"])
        hidden = '<div hidden>' + HTML + '</div>'
        with self.assertRaises(ValueError):
            extract_listings(hidden, SITE)

    def test_ambiguous_duplicate_slug_fails_closed(self):
        conflicting = HTML.replace("Experience: 1 to 3 years", "Experience: 5 to 8 years")
        with self.assertRaises(ValueError):
            extract_listings(HTML + conflicting, SITE)

    def test_identity_and_link_safety(self):
        bad = [SOFTWARE + "&redirect=https://evil.example", SOFTWARE.replace("https:", "http:"),
               SOFTWARE.replace(SITE.host, "evil.example"), SOFTWARE.replace(SITE.host, "evil.example@" + SITE.host),
               SOFTWARE + "#foo", SOFTWARE.replace("/career-portal", "/random")]
        for url in bad:
            self.assertIsNone(parse_application(url))
            self.assertEqual(job_url(url), "")
        candidate = scan(lambda site: HTML)["candidates"][0]
        candidate["external_job_id"] = "fake"
        self.assertIsNotNone(identity(candidate)[1])
        self.assertEqual(job_url(PLSQL), PLSQL)

    def test_fetch_failure_not_closed(self):
        report = scan(lambda site: HTML)
        client = DirectClient(lambda site: "<html>maintenance</html>")
        verification = verify_candidates(report["candidates"], PROFILE, ATSClient(1), direct_client=client)
        self.assertEqual(verification["verification_counts"], {"error": 2})
        self.assertEqual(prepare(verification)["jobs"], [])
        self.assertEqual(client.sites_attempted, 1)

    def test_registry_scan_error_has_no_candidates(self):
        report = scan(lambda site: "")
        self.assertEqual(report["status"], "failed")
        self.assertFalse(report["candidates"])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "report.json"
            path.write_text(json.dumps(report))
            self.assertEqual(direct_report(path, 1)["sites_completed"], 0)

    def test_robots_policy_and_no_redirect(self):
        class Response(io.BytesIO):
            def __init__(self, url, body, kind):
                super().__init__(body.encode())
                self.url = url
                self.status = 200
                self.headers = Message()
                self.headers["Content-Type"] = kind
            def geturl(self):
                return self.url
        class Opener:
            def __init__(self, robots, redirect=False):
                self.robots, self.redirect, self.calls = robots, redirect, []
            def open(self, req, timeout):
                self.calls.append(req.full_url)
                if req.full_url.endswith("robots.txt"):
                    return Response(req.full_url, self.robots, "text/plain")
                return Response("https://other.example/careers" if self.redirect else req.full_url, HTML, "text/html")
        disallow = Opener("User-agent: *\nDisallow: /careers")
        with self.assertRaises(ValueError):
            fetch(SITE, opener=disallow)
        self.assertEqual(len(disallow.calls), 1)
        allow = Opener("User-agent: *\nAllow: /")
        self.assertEqual(fetch(SITE, opener=allow), HTML)
        self.assertEqual(len(allow.calls), 2)
        with self.assertRaises(ValueError):
            fetch(SITE, opener=Opener("User-agent: *\nAllow: /", True))

    def test_balanced_profile_six_query_budget_and_rotation(self):
        p = Profile(("Software Engineer I",), ("Bengaluru India",), ("greenhouse", "ashby", "lever"),
                    max_queries=3, freshness="pm")
        p = include_remote(p, PROFILE)
        p, matching = expand_direct_profile(p, PROFILE)
        queries = generate_queries(p)
        self.assertEqual(p.max_queries, 6)
        self.assertIn("PL/SQL Developer", p.roles)
        self.assertIn("Coimbatore", matching.locations)
        for off in range(0, len(queries), 6):
            window = queries[off:off+6]
            self.assertEqual(sum(q.scope == "web" for q in window), len(window)//2)
        web = next(q for q in queries if q.scope == "web")
        self.assertNotIn("include_domains", TavilySearch.parameters(p, web))
        self.assertNotIn("time_range", TavilySearch.parameters(p, web))
        ats = next(q for q in queries if q.scope != "web")
        self.assertEqual(TavilySearch.parameters(p, ats)["time_range"], "month")
        self.assertEqual(TavilySearch.parameters(p, ats)["include_domains_mode"], "restrict")

    def test_unknown_web_lead_not_auto_fetched(self):
        q = SearchQuery("PL/SQL Developer", "Chennai", "web", "PL/SQL Developer Chennai careers")
        c = parse_candidate({"url": "https://example.com/careers", "title": "Careers at Example",
                             "description": "PL/SQL Developer"}, q)
        self.assertEqual(c.provider, "web")
        result = site_leads({"candidates": [asdict(c), asdict(c)]})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["status"], "unverified")
        known = parse_candidate({"url": SITE.careers_url, "title": "Careers at RedCloud",
                                 "description": "software developer"}, q)
        self.assertEqual(site_leads({"candidates": [asdict(known)]}), [])
        recorded = verify_candidates([asdict(c)], PROFILE, ATSClient(1))
        self.assertEqual(recorded["verification_counts"], {"unsupported": 1})


    def test_end_to_end_pilot_writes_verified_csv_and_separate_leads(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            profile = Profile(("Software Engineer I",), ("Bengaluru India",), ("greenhouse", "ashby", "lever"),
                              max_queries=3, freshness="pm")
            (root / "discovery.json").write_text(json.dumps(asdict(profile)))
            (root / "matching.json").write_text(json.dumps(asdict(PROFILE)))
            calls = []
            def run_module(module, args, **kwargs):
                calls.append(module)
                path = Path(args[args.index("--output") + 1])
                if module == "discovery.direct_careers":
                    path.write_text(json.dumps(scan(lambda site: HTML)))
                elif module == "discovery.engine":
                    effective = Profile.load(Path(args[args.index("--profile") + 1]))
                    offset = int(args[args.index("--query-offset") + 1])
                    planned = int(args[args.index("--max-queries") + 1])
                    lead = parse_candidate({"url": "https://example.com/careers", "title": "Careers at Example",
                        "description": "Software Developer"}, SearchQuery("Software Developer", "Chennai", "web", "test"))
                    path.write_text(json.dumps({"schema_version": 1, "mode": "live", "status": "success",
                        "search_provider": "tavily", "queries_attempted": planned, "queries_completed": planned,
                        "queries_planned": planned, "candidate_count": 1, "candidates": [asdict(lead)],
                        "next_query_offset": (offset + planned) % len(generate_queries(effective))}))
                elif module == "verification.engine":
                    from verification.engine import read_reports
                    candidates = read_reports([Path(a) for a in args[:args.index("--profile")]])
                    self.assertEqual({c["provider"] for c in candidates}, {"direct"})
                    path.write_text(json.dumps(verify_candidates(candidates, PROFILE, ATSClient(1),
                                                               direct_client=DirectClient(lambda site: HTML))))
                else:
                    self.fail("Pilot must not invoke the database importer")
                return 0
            with patch.dict(os.environ, {"TAVILY_API_KEY": "synthetic-only"}, clear=True),                  patch("automation.runner.run_module", side_effect=run_module),                  patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                code = runner.main(["--direct-careers", "--include-remote", "--no-import", "--max-queries", "6",
                    "--discovery-profile", str(root / "discovery.json"), "--verification-profile",
                    str(root / "matching.json"), "--reports-dir", str(root / "reports")])
            self.assertEqual(code, 0)
            self.assertEqual(calls, ["discovery.direct_careers", "discovery.engine", "verification.engine"])
            summary = json.loads(next((root / "reports").glob("*/run-summary.json")).read_text())
            self.assertEqual(summary["queries_planned"], 6)
            self.assertEqual(summary["stages"]["import"], "skipped")
            self.assertEqual(summary["career_site_lead_count"], 1)
            self.assertEqual(len(summary["shortlist"]), 2)
            self.assertEqual(summary["verification"]["decision_counts"], {"review": 2})
            self.assertIn(PLSQL, Path(summary["reports"]["shortlist_csv"]).read_text(encoding="utf-8-sig"))
            self.assertEqual(json.loads(Path(summary["reports"]["career_site_leads"]).read_text())["leads"][0]["status"], "unverified")

    def test_non_engineering_direct_roles_are_filtered(self):
        page = HTML.replace("</body>", """
          <article><h3>Digital Marketing Executive</h3><p>Experience: 1 to 2 years</p>
          <div>Chennai (OMR)</div><a href="/career-portal?role=digital-marketing-executive">Apply now</a></article>
          <article><h3>UI/UX Designer</h3><p>Experience: 1 to 3 years</p>
          <div>Chennai (OMR)</div><a href="/career-portal?role=ui-ux-designer">Apply now</a></article>
          </body>""")
        result = verify_candidates(scan(lambda site: page)["candidates"], PROFILE, ATSClient(1),
                                   direct_client=DirectClient(lambda site: page))
        self.assertEqual(result["verification_counts"], {"published": 4})
        self.assertEqual(result["decision_counts"], {"filtered": 2, "review": 2})
        self.assertEqual({x["external_job_id"] for x in result["jobs"] if x["decision"] == "filtered"},
                         {"digital-marketing-executive", "ui-ux-designer"})

    def test_title_rules(self):
        self.assertEqual(role_fit("PL/SQL Developer"), "match")
        self.assertEqual(role_fit("Senior Oracle Developer"), "mismatch")
        self.assertEqual(role_fit("Oracle Database Administrator"), "unknown")


if __name__ == "__main__":
    unittest.main()
