"""New public-feed adapters: identity, request budgets, matching and CSV."""
import csv
import io
import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError

from discovery.company_monitor import Company, monitor
from discovery.engine import SearchQuery, parse_candidate
from notifications.telegram import format_csv, job_url
from persistence.importer import prepare
from verification.ats import ATSClient
from verification.engine import identity, verify_candidates
from verification.matching import MatchProfile
from dataclasses import asdict
from test_verification import FakeOpener, ID1, ID2, JD

QUERY = SearchQuery("", "", "web", "test")
PROFILE = MatchProfile(1.7, .5, ("Bengaluru", "Bangalore"), "IN", True, ("Java", "SQL"), ())
SR = Company("Example", "configured", "https://jobs.smartrecruiters.com/example", "smartrecruiters", "example")
PP = Company("Example", "configured", "https://example.pinpointhq.com", "pinpoint", "example")
WA = Company("Example", "configured", "https://apply.workable.com/example", "workable", "example")
GH = Company("Other", "configured", "https://job-boards.greenhouse.io/other", "greenhouse", "other")
SHORT = "ABCDEF1234"
SR_URL = "https://jobs.smartrecruiters.com/example/744000123456789"
PP_URL = f"https://example.pinpointhq.com/postings/{ID1}"
WA_URL = f"https://apply.workable.com/example/j/{SHORT}"
WA_API = "https://www.workable.com/api/accounts/example?details=true"
WA_REDIRECT = "https://apply.workable.com/api/v1/widget/accounts/example?details=true"


def sr(**kw):
    return {"id":"744000123456789", "name":"Backend Engineer", "company":{"identifier":"Example","name":"Example"},
            "location":{"city":"Bengaluru","region":"Karnataka","country":"in","remote":False},
            "jobAd":{"sections":{"jobDescription":{"text":JD},"qualifications":{"text":"Java, SQL"}}}, **kw}


def pp(**kw):
    return {"id":"1234", "title":"Backend Engineer", "url":f"https://example.pinpointhq.com/en/postings/{ID1}",
            "location":{"name":"Bengaluru, India"}, "description":JD, "skills_knowledge_expertise":"Java, SQL", **kw}


def wa(**kw):
    return {"shortcode":SHORT, "title":"Backend Engineer", "city":"Bengaluru", "country":"India",
            "description":JD, "telecommuting":False, **kw}


def candidate(url):
    return asdict(parse_candidate({"url":url,"title":"Backend Engineer"}, QUERY))


class ExpandedATSTests(unittest.TestCase):
    def test_canonical_links_and_tampering(self):
        pairs = [(SR_URL.replace("/example/","/Example/")+"-backend-engineer?utm_source=x",SR_URL),
                 (f"https://example.pinpointhq.com/en/postings/{ID1}/?ref=1",PP_URL),
                 (f"https://apply.workable.com/Example/j/{SHORT.lower()}/apply",WA_URL)]
        for original, canonical in pairs:
            with self.subTest(original=original):
                row = candidate(original)
                self.assertEqual(row["source_url"], canonical)
                self.assertIsNone(identity(row)[1])
                self.assertIsNotNone(identity({**row,"external_job_id":"other"})[1])
        self.assertIsNone(parse_candidate({"url":"https://apply.workable.com/j/"+SHORT,"title":"Backend Engineer"},QUERY))
        bad = parse_candidate({"url":PP_URL.replace(".pinpointhq.com",".pinpointhq.com.evil.org"),"title":"Engineer"}, QUERY)
        self.assertTrue(bad is None or bad.provider != "pinpoint")

    def test_smartrecruiters_pagination_and_filtered_fallback(self):
        opener = FakeOpener([{"content":[],"totalFound":0},{"content":[sr()],"totalFound":2},
                             {"content":[sr(id="744000123456780")],"totalFound":2}])
        c = ATSClient(opener=opener)
        items, more = c.fetch_board_page("smartrecruiters","example",limit=1,country="IN")
        self.assertTrue(more)
        self.assertEqual(len(items),1)
        self.assertIn("country=in",opener.requests[0].full_url)
        self.assertNotIn("country=",opener.requests[1].full_url)
        self.assertFalse(c.fetch_board_page("smartrecruiters","example",limit=1,offset=1,country="IN")[1])
        self.assertNotIn("country=",opener.requests[2].full_url)

    def test_smartrecruiters_detail_and_mismatch(self):
        opener = FakeOpener([sr(), sr(company={"identifier":"other"})])
        c = ATSClient(opener=opener)
        result = c.verify("smartrecruiters","example","744000123456789")
        self.assertEqual(result.status,"published")
        self.assertIn("Java",result.posting.description)
        self.assertEqual(c.verify("smartrecruiters","example","744000123456789").status,"error")

    def test_pinpoint_uses_posting_uuid_and_cache(self):
        c = ATSClient(opener=FakeOpener([{"data":[pp(),pp(url=PP_URL.replace(ID1,ID2))]}]))
        a = c.verify("pinpoint","example",ID1)
        b = c.verify("pinpoint","example",ID2)
        self.assertEqual((a.status,b.status,c.requests),("published","published",1))
        self.assertEqual(a.posting.application_url,PP_URL)

    def test_pinpoint_deadline_and_invalid_entry(self):
        c = ATSClient(opener=FakeOpener([{"data":[pp(deadline_at="2025-01-01T00:00:00Z"),{}]}]),
                      now=datetime(2026,1,1,tzinfo=timezone.utc))
        self.assertEqual(c.verify("pinpoint","example",ID1).status,"deadline_passed")
        self.assertEqual(c.verify("pinpoint","example",ID2).status,"error")

    def test_workable_one_exact_redirect_and_cache(self):
        opener = FakeOpener([HTTPError(WA_API,302,"redirect",{"Location":WA_REDIRECT},None),
                             {"name":"Example","jobs":[wa()]}])
        c = ATSClient(opener=opener)
        self.assertEqual(c.verify("workable","example",SHORT).status,"published")
        self.assertEqual(c.verify("workable","example",SHORT).status,"published")
        self.assertEqual(c.requests,2)
        self.assertEqual([r.full_url for r in opener.requests],[WA_API,WA_REDIRECT])

    def test_workable_rejects_other_account_and_host(self):
        for target in (WA_REDIRECT.replace("/example?","/other?"),"https://evil.example/api/v1/widget/accounts/example?details=true"):
            opener = FakeOpener([HTTPError(WA_API,302,"redirect",{"Location":target},None)])
            result = ATSClient(opener=opener).verify("workable","example",SHORT)
            self.assertEqual(result.status,"error")
            self.assertEqual(len(opener.requests),1)

    def test_workable_budget_exhaustion_not_checked(self):
        opener = FakeOpener([HTTPError(WA_API,302,"redirect",{"Location":WA_REDIRECT},None)])
        result = ATSClient(1,opener=opener).verify("workable","example",SHORT)
        self.assertEqual(result.status,"not_checked")

    def test_board_missing_vs_not_found(self):
        for provider,job in [("pinpoint",ID1),("workable",SHORT)]:
            result = ATSClient(opener=FakeOpener([HTTPError("https://example.org",404,"missing",{},None)])).verify(provider,"example",job)
            self.assertEqual(result.status,"error")

    def test_monitor_all_providers_prepare_and_csv(self):
        listing = FakeOpener([{"content":[sr()],"totalFound":1},{"data":[pp()]},{"jobs":[wa()]}])
        discovery = monitor([SR,PP,WA],PROFILE,ATSClient(opener=listing),max_boards=3)
        self.assertEqual(discovery["candidate_count"],3)
        rows = discovery["candidates"]
        c = ATSClient(opener=FakeOpener([sr(),{"data":[pp()]},{"jobs":[wa()]}]))
        report = verify_candidates(rows,PROFILE,c)
        payload = prepare(report)
        self.assertEqual(payload["counts"]["definitive_records"],3)
        self.assertEqual({r["verification_status"] for r in report["jobs"]},{"published"})
        csv_report = {"shortlist":[{"title":"Backend Engineer","source_url":r["source_url"],"decision":"review",
                                  "company":r["board"],"tag":"new"} for r in rows]}
        output = format_csv(csv_report).decode("utf-8-sig")
        for url in [SR_URL, PP_URL, WA_URL]:
            self.assertIn(url,output)
        self.assertEqual(job_url(PP_URL.replace(".pinpointhq.com",".pinpointhq.com.evil.org")),"")

    def test_first_page_fairness_under_budget(self):
        entries = [sr(id=str(744000123456000+i)) for i in range(100)]
        opener = FakeOpener([{"content":entries,"totalFound":500},{"jobs":[]}])
        report = monitor([SR,GH],PROFILE,ATSClient(2,opener=opener),max_boards=2,max_pages=3)
        self.assertEqual(report["boards"][1]["status"],"success")
        self.assertEqual(report["boards"][0]["status"],"partial")
        self.assertEqual(report["board_requests_attempted"],2)

    def test_dry_run_estimates_redirect_and_board_cache(self):
        report = verify_candidates([candidate(PP_URL),candidate(WA_URL),candidate(SR_URL)],
                                   PROFILE,ATSClient(opener=FakeOpener([])),dry_run=True)
        self.assertEqual(report["estimated_ats_requests"],4)
        self.assertEqual(report["ats_requests_attempted"],0)

if __name__ == "__main__":
    unittest.main()
