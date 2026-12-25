"""Offline company-registry and public-board listing tests."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from discovery.company_monitor import (Company, DEFAULT_REGISTRY, MAX_DAILY_BOARDS, DEFAULT_DAILY_BOARD_REQUESTS,
                                       load_registry, choose_boards, monitor, main)
from persistence.importer import prepare
from verification.ats import ATSClient
from verification.engine import identity, read_reports, verify_candidates
from verification.matching import MatchProfile
from test_verification import FakeOpener, ID1, ID2, gh_payload, lever_payload, ashby_payload

PROFILE = MatchProfile(1.7, .5, ("Bengaluru", "Bangalore"), "IN", True, ("Java", "SQL"), ())
GH = Company("Example One", "configured", "https://job-boards.greenhouse.io/example-demo", "greenhouse", "example-demo")
LEVER = Company("Example Two", "configured", "https://jobs.lever.co/example-demo", "lever", "example-demo")
ASHBY = Company("Example Three", "configured", "https://jobs.ashbyhq.com/example-demo", "ashby", "example-demo")


def gh(job=123, title="Software Engineer I", location="Bengaluru"):
    return {"id":job, "title":title, "location":{"name":location},"internal_job_id":1}


class CompanyTests(unittest.TestCase):
    def test_seed_registry_and_round_robin_selection(self):
        companies = load_registry(DEFAULT_REGISTRY)
        self.assertEqual(len(companies),82)
        self.assertEqual(sum(c.status=="configured" for c in companies),79)
        self.assertEqual(sum(c.status=="connector_pending" for c in companies),3)
        selected, next_offset, eligible = choose_boards(companies, 48, 6, PROFILE)
        self.assertEqual((next_offset, eligible), (54,79))
        self.assertEqual(len({c.company for c in selected}),6)

    def test_expanded_registry_fits_daily_budget(self):
        companies = load_registry(DEFAULT_REGISTRY)
        selected, next_offset, eligible = choose_boards(companies, 0, MAX_DAILY_BOARDS, PROFILE)
        self.assertEqual((len(selected), next_offset, eligible), (79, 0, 79))
        # First page for all boards including Workable's redirect and
        # potentially empty SmartRecruiters country-filter cross-check.
        self.assertLessEqual(sum(2 if c.provider in ("workable", "smartrecruiters") else 1
                                 for c in selected), DEFAULT_DAILY_BOARD_REQUESTS)
        added, next_offset, _ = choose_boards(companies, 20, 10, PROFILE)
        self.assertEqual([c.company for c in added],
                         ["Meesho", "CRED", "Zeta", "InMobi", "Glean", "Twilio",
                          "Cloudflare", "Hevo Data", "SuperApp", "Appian"])
        self.assertEqual(next_offset, 30)
        added, next_offset, _ = choose_boards(companies, 30, 20, PROFILE)
        self.assertEqual([c.company for c in added],
                         ["Conviva", "FourKites", "Everpure", "GitLab", "Couchbase",
                          "Platform Science", "Arcana Analytics", "Dscout", "Instawork",
                          "Safe Security", "Mindtickle", "PDI Technologies", "ValGenesis",
                          "Acceldata", "Sophos", "Abnormal AI", "AiPrise", "Avoca",
                          "Supabase", "Secfix"])
        self.assertEqual(next_offset, 50)

    def test_expanded_board_cli_preview_and_upper_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)/"profile.json"
            profile.write_text(json.dumps({"experience_years":1.7,"locations":["Bengaluru"],
                "country":"IN","allow_remote_in_country":True,"preferred_skills":["Java"],"excluded_boards":[]}))
            with patch("sys.stdout", new=io.StringIO()) as output, patch("discovery.company_monitor.ATSClient") as client:
                self.assertEqual(main(["--profile",str(profile),"--max-boards","79","--max-requests","140","--dry-run"]),0)
                client.assert_not_called()
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["boards_planned"],79)
            self.assertEqual(plan["tavily_credits_used"],0)
            with patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(main(["--profile",str(profile),"--max-boards","101","--dry-run"]),1)

    def test_registry_rejects_wrong_url_and_duplicate_board(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"registry.json"
            for companies in [
                [{"company":"Fake","status":"configured","provider":"greenhouse","board":"example",
                  "career_url":"https://other.example/example"}],
                [{"company":"A","status":"configured","provider":"lever","board":"example",
                  "career_url":"https://jobs.lever.co/example"},
                 {"company":"B","status":"configured","provider":"lever","board":"example",
                  "career_url":"https://jobs.lever.co/example"}]]:
                path.write_text(json.dumps({"schema_version":1,"companies":companies}))
                with self.assertRaises(ValueError):
                    load_registry(path)

    def test_official_endpoints_and_candidate_verification_compatibility(self):
        opener = FakeOpener([{"jobs":[gh()]},
                             [lever_payload(categories={"location":"Bangalore"},country="IN")],
                             {"jobs":[ashby_payload(location="Bengaluru",address={"postalAddress":{"addressCountry":"IN"}})]}])
        report = monitor([GH,LEVER,ASHBY], PROFILE, ATSClient(opener=opener),max_boards=3)
        self.assertEqual(report["status"],"success")
        self.assertEqual(report["candidate_count"],3)
        self.assertEqual(report["tavily_credits_used"],0)
        self.assertEqual(report["board_requests_attempted"],3)
        self.assertTrue(all(identity(c)[1] is None for c in report["candidates"]))
        self.assertTrue(all(c["verification_status"]=="unverified" for c in report["candidates"]))
        urls = [r.full_url for r in opener.requests]
        self.assertEqual(urls,["https://boards-api.greenhouse.io/v1/boards/example-demo/jobs",
                               "https://api.lever.co/v0/postings/example-demo?mode=json&skip=0&limit=100",
                               "https://api.ashbyhq.com/posting-api/job-board/example-demo"])
        verified = verify_candidates(report["candidates"], PROFILE, ATSClient(opener=FakeOpener([
            gh_payload(location={"name":"Bengaluru"}), lever_payload(categories={"location":"Bangalore"},country="IN"),
            {"jobs":[ashby_payload(location="Bengaluru",address={"postalAddress":{"addressCountry":"IN"}})]}])))
        self.assertEqual(prepare(verified)["counts"]["definitive_records"],3)

    def test_screening_and_fair_board_caps(self):
        opener = FakeOpener([{"jobs":[gh(123),gh(124),gh(125,title="Senior Software Engineer"),
                              gh(126,location="New York"),gh(123), {"id":127,"title":"General interest","internal_job_id":None}]},
                             [lever_payload(categories={"location":"Bengaluru"}, country="IN")]])
        report = monitor([GH,LEVER],PROFILE,ATSClient(opener=opener),max_boards=2,max_candidates=2)
        self.assertEqual([x["provider"] for x in report["candidates"]],["greenhouse","lever"])
        self.assertEqual(report["boards"][0]["screened_role"],1)
        self.assertEqual(report["boards"][0]["screened_location"],1)
        self.assertEqual(report["boards"][0]["duplicate_entries"],1)
        self.assertEqual(report["boards"][0]["unlisted_entries"],1)
        self.assertEqual(report["eligible_candidates"],3)

    def test_specializations_and_explicit_foreign_remote_screened(self):
        entries = [gh(123), gh(124, title="Software Development Engineer in Test II"),
                   gh(125, title="Device Software Engineer (Firmware)"),
                   gh(126, title="Software Engineer (Remote Eligible in Bulgaria)", location="Remote"),
                   gh(127, title="Software Engineer - Full Stack")]
        report = monitor([GH], PROFILE, ATSClient(opener=FakeOpener([{"jobs": entries}])))
        self.assertEqual(report["boards"][0]["screened_role"], 2)
        self.assertEqual(report["boards"][0]["screened_location"], 1)
        self.assertEqual(report["eligible_candidates"], 2)

    def test_remote_india_and_worldwide_retained_foreign_restrictions_screened(self):
        entries = [gh(123, location="Remote - India"), gh(124, location="Remote - Worldwide"),
                   gh(125, location="Remote - Ireland"), gh(126, location="Remote - Estonia"),
                   gh(127, location="Remote"), gh(128, location="Bengaluru")]
        report = monitor([GH], PROFILE, ATSClient(opener=FakeOpener([{"jobs": entries}])))
        self.assertEqual(report["boards"][0]["screened_location"], 2)
        self.assertEqual(report["candidate_count"], 4)
        self.assertEqual({c["external_job_id"] for c in report["candidates"]}, {"123", "124", "127", "128"})

    def test_foreign_ashby_identity_and_unlisted_rejected(self):
        foreign = ashby_payload(job=ID2,jobUrl=f"https://jobs.ashbyhq.com/other-board/{ID2}")
        report = monitor([ASHBY], PROFILE, ATSClient(opener=FakeOpener([
            {"jobs":[foreign,ashby_payload(isListed=False)]}])))
        self.assertEqual(report["status"],"partial")
        self.assertEqual(report["candidate_count"],0)
        self.assertEqual(report["boards"][0]["invalid_entries"],1)
        self.assertEqual(report["boards"][0]["unlisted_entries"],1)

    def test_lever_pagination_budget_and_partial(self):
        entries = [lever_payload(id=f"{i:08x}-bbbb-4ccc-8ddd-eeeeeeeeeeee",categories={"location":"Bengaluru"},country="IN")
                   for i in range(100)]
        opener = FakeOpener([entries, []])
        report = monitor([LEVER],PROFILE,ATSClient(opener=opener),max_pages=2,max_candidates=5)
        self.assertEqual(report["status"],"success")
        self.assertIn("skip=100",opener.requests[1].full_url)
        self.assertEqual(report["candidate_count"],5)
        report = monitor([LEVER],PROFILE,ATSClient(opener=FakeOpener([entries])),max_pages=1)
        self.assertEqual(report["status"],"partial")

    def test_rate_limit_and_empty_board_distinguished(self):
        second=Company("Other", "configured", "https://job-boards.greenhouse.io/other","greenhouse","other")
        opener = FakeOpener([HTTPError("https://example.org",429,"rate",{},None),{"jobs":[]}])
        report=monitor([GH,second,ASHBY],PROFILE,ATSClient(opener=opener))
        self.assertEqual(report["status"],"partial")
        self.assertEqual(report["board_requests_attempted"],2)
        self.assertEqual([b["status"] for b in report["boards"]],["failed","failed","success"])
        self.assertEqual(report["candidate_count"],0)

    def test_dry_run_no_network_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            out=Path(d)/"dry.json"
            args=["--profile","verification/profile.example.json","--dry-run","--output",str(out)]
            with patch("discovery.company_monitor.ATSClient", side_effect=AssertionError("network")):
                with patch("sys.stdout",new=io.StringIO()),patch("sys.stderr",new=io.StringIO()):
                    self.assertEqual(main(args),0)
                    self.assertEqual(main(args),1)
            with self.assertRaises(ValueError):
                read_reports([out])
