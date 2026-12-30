"""Offline tests for public ATS identity checks and conservative filtering."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from verification.ats import ATSClient, Posting, plain
from verification.engine import identity, main, read_reports, reassess_report, summary, verify_candidates
from verification.matching import DEFAULT_PROFILE, MatchProfile, assess, extract_experience, location_fit, role_fit, skill_hits

ID1 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
ID2 = "11111111-2222-4333-8444-555555555555"
JD = "Requirements\n1+ years of experience in software development\nJava, Spring Boot, SQL and RESTful APIs."


def greenhouse(board="example-demo", job="123"):
    return {"provider": "greenhouse", "board": board, "external_job_id": job,
            "key": f"greenhouse:{board}:{job}", "source_url": f"https://job-boards.greenhouse.io/{board}/jobs/{job}",
            "title_hint": "A search snippet, not an official title"}


def lever(board="example-demo", job=ID1, provider="lever"):
    host = "jobs.lever.co" if provider == "lever" else "jobs.eu.lever.co"
    return {"provider": provider, "board": board, "external_job_id": job, "key": f"{provider}:{board}:{job}",
            "source_url": f"https://{host}/{board}/{job}", "title_hint": "Backend Engineer"}


def ashby(board="example-demo", job=ID1):
    return {"provider": "ashby", "board": board, "external_job_id": job, "key": f"ashby:{board}:{job}",
            "source_url": f"https://jobs.ashbyhq.com/{board}/{job}", "title_hint": "Backend Engineer"}


def web():
    url = "https://unknown.example.org/jobs/article"
    return {"provider": "web", "source_url": url, "key": f"web:{url}", "title_hint": "Software Engineer"}


def gh_payload(**changes):
    return {"id": 123, "title": "Backend Engineer", "internal_job_id": 555,
            "company_name": "Example employer", "location": {"name": "Toronto, Canada"},
            "content": "&lt;h3&gt;Requirements&lt;/h3&gt;&lt;li&gt;1+ years of experience in software development&lt;/li&gt;"
                       "&lt;li&gt;Java, Spring Boot and SQL&lt;/li&gt;", **changes}


def lever_payload(**changes):
    return {"id": ID1, "text": "Software Engineer I", "categories": {"location": "Remote - Canada", "commitment": "Full-time"},
            "country": "CA", "workplaceType": "remote", "descriptionPlain": "Join our software team",
            "lists": [{"text": "Requirements", "content": "<li>1+ years of professional software development experience</li><li>Java</li>"}],
            **changes}


def ashby_payload(job=ID1, **changes):
    return {"title": "Backend Developer", "jobUrl": f"https://jobs.ashbyhq.com/example-demo/{job}",
            "applyUrl": f"https://jobs.ashbyhq.com/example-demo/{job}/apply",
            "isListed": True, "location": "Ottawa", "descriptionPlain": JD,
            "workplaceType": "Hybrid", "employmentType": "FullTime",
            "address": {"postalAddress": {"addressCountry": "Canada", "addressLocality": "Ottawa"}},
            **changes}


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("Unexpected extra request")
        data = self.responses.pop(0)
        if isinstance(data, Exception):
            raise data
        if isinstance(data, bytes):
            return io.BytesIO(data)
        return io.BytesIO(json.dumps(data).encode())


class ATSTests(unittest.TestCase):
    def test_greenhouse_expected_identity_and_clean_description(self):
        opener = FakeOpener([gh_payload()])
        r = ATSClient(opener=opener).verify("greenhouse", "example-demo", "123")
        self.assertEqual(r.status, "published")
        self.assertEqual(r.posting.title, "Backend Engineer")
        self.assertEqual(r.posting.company_name, "Example employer")
        self.assertIn("1+ years of experience in software development", r.posting.description)
        self.assertNotIn("<li>", r.posting.description)
        self.assertEqual(opener.requests[0].get_method(), "GET")
        self.assertEqual(opener.requests[0].full_url, "https://boards-api.greenhouse.io/v1/boards/example-demo/jobs/123")
        self.assertIsNone(opener.requests[0].get_header("Authorization"))

    def test_greenhouse_prospect_and_deadline(self):
        now = datetime(2026, 12, 24, tzinfo=timezone.utc)
        for data, status in [(gh_payload(internal_job_id=None), "unlisted"),
                             (gh_payload(application_deadline="2026-12-01T00:00:00Z"), "deadline_passed"),
                             (gh_payload(id=999), "error")]:
            with self.subTest(status=status):
                self.assertEqual(ATSClient(opener=FakeOpener([data]), now=now).verify("greenhouse", "example-demo", "123").status, status)

    def test_lever_both_domains_requirements_and_country(self):
        for provider, host in [("lever", "api.lever.co"), ("lever_eu", "api.eu.lever.co")]:
            opener = FakeOpener([lever_payload()])
            r = ATSClient(opener=opener).verify(provider, "example-demo", ID1)
            self.assertEqual(r.status, "published")
            self.assertIn("Java", r.posting.description)
            self.assertIn("1+ years", r.posting.description)
            self.assertEqual(r.posting.countries, ["CA"])
            self.assertEqual(opener.requests[0].full_url, f"https://{host}/v0/postings/example-demo/{ID1}")

    def test_ashby_board_list_cache_and_exact_uuid(self):
        opener = FakeOpener([{"jobs": [ashby_payload(), ashby_payload(ID2, location="Toronto")]}])
        client = ATSClient(opener=opener)
        a = client.verify("ashby", "example-demo", ID1)
        b = client.verify("ashby", "example-demo", ID2)
        self.assertEqual((a.status, b.status), ("published", "published"))
        self.assertEqual(client.requests, 1)
        self.assertEqual(opener.requests[0].full_url, "https://api.ashbyhq.com/posting-api/job-board/example-demo")
        self.assertIn("Canada", a.posting.countries)

    def test_ashby_missing_unlisted_inconclusive(self):
        for payload, status in [({"jobs": []}, "not_found"),
                                ({"jobs": [ashby_payload(isListed=False)]}, "unlisted"),
                                ({"jobs": [{"title": "Malformed"}]}, "error"),
                                ({}, "error")]:
            self.assertEqual(ATSClient(opener=FakeOpener([payload])).verify("ashby", "example-demo", ID1).status, status)

    def test_not_found_not_confused_with_network_failure(self):
        for exc, expected in [(HTTPError("https://example.org", 404, "secret", {}, None), "not_found"),
                              (HTTPError("https://example.org", 403, "secret", {}, None), "error"),
                              (URLError("secret"), "error")]:
            r = ATSClient(opener=FakeOpener([exc])).verify("greenhouse", "example-demo", "123")
            self.assertEqual(r.status, expected)
            self.assertNotIn("secret", r.reason)

    def test_rate_limits_and_budget(self):
        opener = FakeOpener([HTTPError("https://example.org", 429, "rate limited", {}, None), lever_payload()])
        client = ATSClient(max_requests=2, opener=opener)
        self.assertEqual(client.verify("greenhouse", "example-demo", "123").status, "error")
        self.assertEqual(client.verify("greenhouse", "example-demo", "456").status, "error")
        self.assertEqual(client.requests, 1)
        self.assertEqual(client.verify("lever", "example-demo", ID1).status, "published")
        self.assertEqual(client.verify("lever", "example-demo", ID2).status, "not_checked")
        self.assertEqual(len(opener.requests), 2)

    def test_invalid_identity_never_fetches(self):
        opener = FakeOpener([])
        client = ATSClient(opener=opener)
        for provider, board, job in [("web", "example", "1"), ("greenhouse", "../test", "123"),
                                     ("lever", "example", "https://evil.test"), ("ashby", "..", ID1)]:
            self.assertEqual(client.verify(provider, board, job).status, "invalid")
        self.assertEqual(client.requests, 0)

    def test_html_treatment_no_scripts_or_styles(self):
        self.assertEqual(plain("&amp;lt;p&amp;gt;Java&amp;lt;/p&amp;gt;", markup=True), "Java")
        self.assertEqual(plain("<p>Java</p><script>secret</script><style>no</style><li>SQL</li>", markup=True), "Java\nSQL")


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.profile = MatchProfile.load(DEFAULT_PROFILE)

    def test_target_role_seniority(self):
        for title in ("Backend Engineer", "Software Engineer II", "Software Development Engineer", "Java Developer", "SDE1"):
            self.assertEqual(role_fit(title), "match", title)
        for title in ("Senior Software Engineer", "Sr. Backend Engineer", "SDE 3", "Software Engineer III",
                      "Staff Software Engineer", "DevOps Engineer", "Principal Platform Engineer", "Research Engineer",
                      "Frontend Software Engineer", "Software Engineer Intern"):
            self.assertEqual(role_fit(title), "mismatch", title)

    def test_location_preference_remote_restrictions(self):
        for post, expected in [
            (Posting("x", locations=["Toronto, Canada"]), "match"),
            (Posting("x", locations=["Ottawa", "Montreal"]), "match"),
            (Posting("x", locations=["Remote"], countries=["CA"], workplace_type="remote"), "match"),
            (Posting("x", locations=["Remote - US"], workplace_type="remote"), "mismatch"),
            (Posting("x", locations=["Remote"], workplace_type="remote"), "unknown"),
            (Posting("x", locations=["Canada"], countries=["CA"]), "unknown"),
            (Posting("x", locations=["Seattle, United States"], countries=["US"]), "mismatch"),
            (Posting("x", locations=["Seongnam, Korea"]), "mismatch"),
            (Posting("x"), "unknown"),
            (Posting("x", locations=["Toronto"], countries=["US"]), "unknown"),
        ]:
            self.assertEqual(location_fit(post, self.profile), expected, post)

    def test_india_and_worldwide_remote_location_restrictions(self):
        profile = MatchProfile(1.7, .5, ("Bengaluru", "Bangalore", "Chennai"), "IN", True, ("Java",), ())
        for locations, countries, title, desc, expected in [
            (["Remote - India"], [], "Backend Engineer", "", "match"),
            (["Remote - IN"], [], "Backend Engineer", "", "match"),
            (["Remote - Worldwide"], [], "Backend Engineer", "", "match"),
            (["Worldwide"], [], "Backend Engineer", "", "match"),
            (["Remote - Ireland"], [], "Software Engineer", "", "mismatch"),
            (["Remote - Estonia"], [], "Software Engineer", "", "mismatch"),
            (["Remote - US only"], [], "Software Engineer", "", "mismatch"),
            (["Remote - Europe"], [], "Software Engineer", "", "mismatch"),
            (["Remote - APAC"], [], "Software Engineer", "", "unknown"),
            (["Remote - India / Ireland"], [], "Software Engineer", "", "match"),
            (["Remote - India"], ["IE"], "Software Engineer", "", "unknown"),
            (["Remote - Worldwide except India"], [], "Software Engineer", "", "mismatch"),
            (["Remote"], [], "Software Engineer (Remote - Worldwide (except India))", "", "mismatch"),
            (["Remote - Worldwide"], [], "Software Engineer", "Remote work is available worldwide, excluding India.", "mismatch"),
            (["Remote - Worldwide"], [], "Software Engineer", "Candidates must be based in Europe.", "mismatch"),
            (["Remote"], [], "Software Engineer", "You must be based in India.", "match"),
            (["Remote"], [], "Software Engineer", "Candidates must reside in Ireland or Estonia.", "mismatch"),
            (["Remote"], [], "Software Engineer", "You must be based in the US to support India clients.", "mismatch"),
            (["Remote - India"], [], "Software Engineer", "Candidates must be based in Ireland.", "unknown"),
            (["Remote"], [], "Software Engineer", "We build products in India and serve customers worldwide.", "unknown"),
            (["Remote"], [], "Software Engineer (Remote - Estonia)", "", "mismatch"),
            (["Remote"], [], "Software Engineer (Remote - Worldwide)", "", "match"),
            (["Bengaluru"], [], "Software Engineer", "", "match"),
            (["Chennai"], [], "Software Engineer", "", "match"),
        ]:
            with self.subTest(locations=locations, countries=countries, title=title, desc=desc):
                self.assertEqual(location_fit(Posting(title, locations=locations, countries=countries,
                                                       description=desc), profile), expected)
        disabled = MatchProfile(1.7, .5, ("Bengaluru",), "IN", False, ("Java",), ())
        self.assertEqual(location_fit(Posting("Backend Engineer", locations=["Remote - India"]), disabled), "mismatch")
        self.assertEqual(location_fit(Posting("Backend Engineer", locations=["Remote - India"], workplace_type="hybrid"),
                                      profile), "unknown")

    def test_experience_ranges_and_skill_specific_exclusion(self):
        samples = [
            ("1+ years of experience in software development", 1),
            ("3–5 years of hands-on software engineering experience", 3),
            ("Minimum 5 years’ professional experience", 5),
            ("2+ years of professional software development experience", 2),
            ("6 years of experience in the position offered or related", 6),
            ("Experience: 2 years", 2),
        ]
        for line, number in samples:
            self.assertEqual(extract_experience(line)[0]["minimum_years"], number, line)
        self.assertFalse(extract_experience("5 years of experience with AWS. Prior software development experience is helpful."))
        self.assertFalse(extract_experience("About Us\nOur company has 20 years of industry experience"))
        self.assertEqual(extract_experience("Preferred Qualifications:\n5+ years of professional software experience")[0]["kind"], "preferred")
        self.assertEqual(extract_experience("Recommended 4 - 6 years of experience in software engineering")[0]["kind"], "preferred")

    def test_match_stretch_unknown_and_filtered(self):
        base = {"title": "Junior Software Engineer", "locations": ["Toronto"],
                "description": JD}
        for update, expected in [
            ({}, "recommended"),
            ({"description": "2 years of experience in software development\nJava"}, "review"),
            ({"description": "5 years of professional software development experience\nJava"}, "filtered"),
            ({"description": "Java and SQL"}, "review"),
            ({"locations": ["Remote - US"]}, "filtered"),
            ({"locations": ["Remote"]}, "review"),
            ({"title": "Senior Software Engineer"}, "filtered"),
            ({"description": "1+ years of experience in software development\nMachine learning only"}, "review"),
            ({"employment_type": "Intern"}, "filtered"),
        ]:
            r = assess(Posting(**{**base, **update}), self.profile)
            self.assertEqual(r["decision"], expected, r)

    def test_experience_requirement_not_optional_skill(self):
        evidence = extract_experience("At least 4+ years of experience in software development, ideally using Ruby.")
        self.assertEqual(evidence[0]["minimum_years"], 4)
        self.assertEqual(evidence[0]["kind"], "required_or_stated")
        self.assertEqual(extract_experience("3 years of software development experience preferred")[0]["kind"], "preferred")

    def test_on_job_and_role_specific_experience(self):
        evidence = extract_experience("4 years of relevant on-the-job experience developing enterprise applications.")
        self.assertEqual((evidence[0]["minimum_years"], evidence[0]["kind"]), (4, "required_or_stated"))
        evidence = extract_experience("Seeking an engineer with 3 to 5 years of experience in Python development and Django.")
        self.assertEqual((evidence[0]["minimum_years"], evidence[0]["maximum_years"], evidence[0]["kind"]), (3, 5, "role_specific"))
        post = Posting("Software Engineer", locations=["Toronto"], description="3 to 5 years of experience in Python development. Java familiarity.")
        r = assess(post, self.profile)
        self.assertEqual(r["decision"], "filtered")
        self.assertIsNone(r["minimum_experience_years"])
        self.assertEqual(r["minimum_role_experience_years"], 3)

    def test_role_heading_resets_company_section(self):
        for heading in ("Job Description", "About the Role", "Role Overview", "Responsibilities"):
            description = ("About Us\nOur company has 20 years of industry experience.\n" + heading
                           + "\n3 years of experience in software development. Java.")
            evidence = extract_experience(description)
            self.assertEqual([(e["minimum_years"], e["kind"]) for e in evidence], [(3, "required_or_stated")])

    def test_hiring_intro_resets_company_section_without_heading(self):
        description = ("About Us\nOur team has 15 years of professional experience.\n"
                       "We are seeking a software developer with 3 to 5 years of experience in Python development.")
        evidence = extract_experience(description)
        self.assertEqual([(e["minimum_years"], e["kind"]) for e in evidence], [(3, "role_specific")])
        post = Posting("Software Engineer", locations=["Toronto"], description=description)
        self.assertEqual(assess(post, self.profile)["decision"], "filtered")
        self.assertFalse(extract_experience("About Us\nWe have 20 years of professional experience."))

    def test_alternative_levels_and_paths_stay_review(self):
        for description in [
            "Senior: 6 years of software development experience. Staff: 10 years of software development experience. Java.",
            "4 years of software development experience or 2 years of software development experience with a degree. Java.",
        ]:
            r = assess(Posting("Software Engineer", locations=["Toronto"], description=description), self.profile)
            self.assertTrue(r["experience_ambiguous"])
            self.assertIsNone(r["minimum_experience_years"])
            self.assertEqual(r["decision"], "review")
        self.assertEqual(role_fit("Device Software Engineer (Functional Safety)"), "mismatch")

    def test_contextual_backend_titles(self):
        self.assertEqual(role_fit("Product Engineer, Backend"), "match")
        self.assertEqual(role_fit("Senior Product Engineer, Backend"), "mismatch")
        self.assertEqual(role_fit("Application Engineer"), "unknown")
        self.assertEqual(role_fit("Application Engineer", "Software development on backend services"), "match")
        self.assertEqual(role_fit("Application Engineer", "Customer support and configuration"), "unknown")
        self.assertEqual(role_fit("Software Engineer - Full Stack", "Develop backend services and React interfaces"), "match")
        self.assertEqual(role_fit("Software Engineer - Full Stack", "Build UI components with React"), "unknown")

    def test_specialized_titles_filtered_before_skill_matching(self):
        for title in ("AI ML Ops Software Engineer", "Software Development Engineer in Test II",
                      "SDET II", "Content Developer", "Salesforce Developer", "Shopify Developer",
                      "Device Software Engineer (Firmware)", "Software Engineer - Mobile iOS"):
            with self.subTest(title=title):
                self.assertEqual(role_fit(title), "mismatch")
                self.assertEqual(assess(Posting(title, locations=["Toronto"], description=JD),
                                        self.profile)["decision"], "filtered")

    def test_occupational_experience_variants(self):
        samples = [
            ("Minimum experience of 4-6 Years required in AI ML Ops", 4, 6, "role_specific"),
            ("3 to 5 years of experience in the software industry", 3, 5, "required_or_stated"),
            ("3–5 years of experience in data engineering", 3, 5, "role_specific"),
            ("3â€“5 years of experience in data engineering", 3, 5, "role_specific"),
            ("8+ years in a Salesforce Developer role", 8, None, "role_specific"),
            ("3-4 years Experience with Java Full Stack", 3, 4, "role_specific"),
            ("You have 3 to 7 years of experience working in Java with solid full-stack experience.", 3, 7, "role_specific"),
            ("4+ years of mobile engineering experience", 4, None, "role_specific"),
            ("3+ years of professional experience in at least one backend language", 3, None, "role_specific"),
            ("3+ years of hands-on Shopify development experience", 3, None, "role_specific"),
        ]
        for line, low, high, kind in samples:
            with self.subTest(line=line):
                evidence = extract_experience(line)[0]
                self.assertEqual((evidence["minimum_years"], evidence["maximum_years"], evidence["kind"]),
                                 (low, high, kind))
                self.assertEqual(assess(Posting("Software Engineer", locations=["Toronto"],
                                                description=line + "\nJava"), self.profile)["decision"], "filtered")
        self.assertFalse(extract_experience("3 years of experience with AWS or Databricks."))
        self.assertFalse(extract_experience("For over 20 years our company has delivered software."))
        self.assertEqual(extract_experience("Preferred Qualifications\n3–5 years of experience in data engineering")[0]["kind"],
                         "preferred")

    def test_shared_senior_staff_floor_and_other_levels(self):
        line = "5+ years (Senior) / 10+ years (Staff) of backend engineering experience"
        post = Posting("Backend Engineer", locations=["Toronto"], description=line + "\nJava")
        result = assess(post, self.profile)
        self.assertEqual(result["minimum_experience_years"], 5)
        self.assertEqual(result["decision"], "filtered")
        self.assertIn(line, result["experience_evidence"][0]["evidence"])
        post.description += "\nJunior: 1 year of software development experience"
        result = assess(post, self.profile)
        self.assertTrue(result["experience_ambiguous"])
        self.assertEqual(result["decision"], "review")
        self.assertEqual(extract_experience("Preferred Qualifications\n" + line)[0]["kind"], "preferred")

    def test_explicit_remote_country_in_title(self):
        profile = MatchProfile(1.7, .5, ("Bengaluru", "Bangalore"), "IN", True, ("Java",), ())
        title = "Software Engineer (Remote Eligible in Bulgaria)"
        self.assertEqual(location_fit(Posting(title, locations=["Remote"]), profile), "mismatch")
        self.assertEqual(location_fit(Posting(title, locations=["Bengaluru"]), profile), "unknown")
        self.assertEqual(location_fit(Posting("Software Engineer - Remote", locations=["Remote"]), profile), "unknown")
        self.assertEqual(location_fit(Posting("Backend Engineer (Bulgaria platform)", locations=["Bengaluru"]), profile), "match")

    def test_india_profile_stretch_and_missing_experience(self):
        profile = MatchProfile(1.7, .5, ("Bengaluru", "Bangalore"), "IN", True, ("Java", "Python"), ())
        for desc, decision, category in [
            ("2+ years of relevant work experience\nJava, Python", "review", "stretch_only"),
            ("Deep experience in identity protocols and Golang", "review", "uncertain"),
            ("3 years of experience in data engineering\nPython", "filtered", None),
        ]:
            result = assess(Posting("Software Engineer", locations=["Bengaluru"], description=desc), profile)
            self.assertEqual((result["decision"], result["review_category"]), (decision, category))

    def test_review_categories(self):
        r = assess(Posting("Product Engineer, Backend", locations=["Toronto"],
                           description="2 years of software development experience. Java."), self.profile)
        self.assertEqual(r["review_category"], "stretch_only")
        r = assess(Posting("Software Engineer", locations=["Remote"],
                           description="2 years of software development experience. Java."), self.profile)
        self.assertEqual(r["review_category"], "stretch_and_uncertain")

    def test_skill_boundaries(self):
        self.assertEqual(skill_hits("JavaScript NoSQL RESTful APIs Spring Boot", ("Java", "SQL", "REST API", "Spring Boot")), ["REST API", "Spring Boot"])

    def test_config_invalid(self):
        raw = json.loads(DEFAULT_PROFILE.read_text())
        for key, val in [("experience_years", -1), ("stretch_years", 4), ("locations", "Canada"), ("country", "Canada"),
                         ("allow_remote_in_country", "yes"), ("excluded_boards", "example-aggregator")]:
            with tempfile.TemporaryDirectory() as d:
                p = Path(d) / "profile.json"
                p.write_text(json.dumps({**raw, key: val}))
                with self.assertRaises(ValueError):
                    MatchProfile.load(p)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.profile = MatchProfile.load(DEFAULT_PROFILE)

    def test_input_identity_tampering(self):
        bad = {**greenhouse(), "board": "../test"}
        self.assertIsNotNone(identity(bad)[1])
        self.assertIsNotNone(identity({**greenhouse(), "provider": ["greenhouse"]})[1])
        self.assertIsNotNone(identity({**greenhouse(), "source_url": "https://example.org/jobs/123"})[1])

    def test_pipeline_dry_run_no_network(self):
        client = ATSClient(opener=FakeOpener([]))
        r = verify_candidates([greenhouse(), greenhouse(), lever("example-aggregator"), ashby(), ashby(job=ID2), web()],
                              self.profile, client, dry_run=True)
        self.assertEqual(r["input_candidates"], 6)
        self.assertEqual(r["distinct_candidates"], 5)
        self.assertEqual(r["duplicates_removed"], 1)
        self.assertEqual(r["estimated_ats_requests"], 2)
        self.assertEqual(client.requests, 0)
        self.assertEqual(r["recommended_count"], 0)

    def test_actual_pipeline_uses_official_not_hint(self):
        client = ATSClient(opener=FakeOpener([gh_payload(), lever_payload(text="Principal Engineer")]))
        r = verify_candidates([greenhouse(), lever(), lever("example-aggregator"), web()], self.profile, client)
        self.assertEqual(r["recommended_count"], 1)
        self.assertEqual(r["ats_requests_attempted"], 2)
        self.assertEqual(r["verification_counts"], {"excluded": 1, "published": 2, "unsupported": 1})
        self.assertEqual(r["decision_counts"], {"filtered": 2, "not_evaluated": 1, "recommended": 1})
        self.assertEqual(summary(r)["recommended"][0]["title"], "Backend Engineer")
        self.assertNotEqual(r["jobs"][0]["title_hint"], r["jobs"][0]["posting"]["title"])

    def test_unknown_never_recommended_and_budget_partial(self):
        client = ATSClient(max_requests=1, opener=FakeOpener([gh_payload(location={"name": "Remote"})]))
        r = verify_candidates([greenhouse(), lever()], self.profile, client)
        self.assertEqual(r["status"], "partial")
        self.assertEqual(r["recommended_count"], 0)
        self.assertEqual(r["jobs"][0]["decision"], "review")
        self.assertEqual(r["jobs"][1]["verification_status"], "not_checked")

    def test_reassess_offline_preserves_original_check_time_and_status(self):
        original = verify_candidates([greenhouse(), lever("example-aggregator"), web()], self.profile,
                                     ATSClient(opener=FakeOpener([gh_payload()])))
        with tempfile.TemporaryDirectory() as d:
            p, o = Path(d) / "verified.json", Path(d) / "reassessed.json"
            p.write_text(json.dumps(original))
            with patch("verification.engine.ATSClient", side_effect=AssertionError("No client allowed")):
                with patch("sys.stdout", new=io.StringIO()):
                    self.assertEqual(main([str(p), "--reassess", "--output", str(o)]), 0)
            result = json.loads(o.read_text())
            self.assertEqual(result["mode"], "reassessment")
            self.assertEqual(result["checked_at"], original["checked_at"])
            self.assertEqual(result["ats_requests_attempted"], 0)
            self.assertEqual(result["verification_counts"], original["verification_counts"])
            self.assertEqual(result["decision_counts"], original["decision_counts"])
            revised = MatchProfile(**{**self.profile.__dict__, "excluded_boards": ("example-demo",)})
            self.assertEqual(reassess_report(p, revised)["recommended_count"], 0)
            self.assertEqual(reassess_report(p, revised)["verification_counts"], original["verification_counts"])

    def test_reassess_rejects_summary_dry_run_and_invalid_posting(self):
        original = verify_candidates([greenhouse()], self.profile, ATSClient(opener=FakeOpener([gh_payload()])))
        malformed = json.loads(json.dumps(original))
        malformed["jobs"][0]["posting"]["locations"] = "not a list"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "report.json"
            for invalid in (summary(original), {**original, "mode": "dry_run"}, malformed):
                p.write_text(json.dumps(invalid))
                with self.assertRaises(ValueError):
                    reassess_report(p, self.profile)

    def test_demo_input_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "demo.json"
            p.write_text(json.dumps({"schema_version": 1, "mode": "demo", "candidates": [greenhouse()]}))
            with self.assertRaises(ValueError):
                read_reports([p])

    def test_cli_bom_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            p, o = Path(d) / "live.json", Path(d) / "out.json"
            p.write_text(json.dumps({"schema_version": 1, "mode": "live", "candidates": [greenhouse()]}), encoding="utf-8-sig")
            with patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(main([str(p), "--dry-run", "--output", str(o)]), 0)
            self.assertEqual(json.loads(o.read_text())["estimated_ats_requests"], 1)
            with patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(main([str(p), "--dry-run", "--output", str(p)]), 1)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8-sig"))["mode"], "live")


if __name__ == "__main__":
    unittest.main()
