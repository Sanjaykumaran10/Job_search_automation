"""Offline orchestration tests with mocked child processes and temporary reports."""
import io
import csv
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from automation import runner
from discovery.engine import DEFAULT_PROFILE as DISCOVERY_PROFILE
from verification.matching import DEFAULT_PROFILE as MATCH_PROFILE, MatchProfile
from test_verification import FakeOpener, greenhouse, gh_payload
from verification.ats import ATSClient
from verification.engine import read_reports, verify_candidates
from discovery.company_monitor import load_registry, monitor
from persistence.importer import read_report, lifecycle_document


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "reports"
        self.args = ["--discovery-profile", str(DISCOVERY_PROFILE),
                     "--verification-profile", str(MATCH_PROFILE),
                     "--reports-dir", str(self.root), "--max-queries", "1", "--max-requests", "2"]
        self.calls = []
        self.registry = Path(self.temp.name) / "company-registry.json"
        self.registry.write_text(json.dumps({"schema_version": 1, "companies": [
            {"company": "Example", "status": "configured",
             "career_url": "https://job-boards.greenhouse.io/example-demo",
             "provider": "greenhouse", "board": "example-demo"},
            {"company": "Pending Example", "status": "connector_pending",
             "career_url": "https://example.com/careers", "provider": None, "board": None}]}))
        self.hybrid = ["--company-monitor", "--company-registry", str(self.registry)]

    def fake_module(self, module, args, **kwargs):
        self.calls.append((module, args, kwargs))
        out = Path(args[args.index("--output") + 1]) if "--output" in args else None
        if module == "discovery.engine":
            offset = int(args[args.index("--query-offset") + 1])
            profile = runner.Profile.load(Path(args[args.index("--profile") + 1]))
            report = {"schema_version": 1, "mode": "live", "search_provider": profile.search_provider,
                      "status": "success", "queries_planned": 1, "queries_attempted": 1,
                      "queries_completed": 1, "candidate_count": 1, "candidates": [greenhouse()],
                      "next_query_offset": (offset + 1) % len(runner.generate_queries(profile))}
            out.write_text(json.dumps(report))
        elif module == "discovery.company_monitor":
            registry = load_registry(Path(args[args.index("--registry") + 1]))
            profile = MatchProfile.load(Path(args[args.index("--profile") + 1]))
            count = int(args[args.index("--max-candidates") + 1])
            client = ATSClient(int(args[args.index("--max-requests") + 1]), opener=FakeOpener([
                {"jobs": [{"id": n, "title": "Backend Engineer", "location": {"name": "Toronto"}}
                          for n in (123, 124)]}]))
            out.write_text(json.dumps(monitor(registry, profile, client, max_boards=1, max_candidates=count)))
        elif module == "verification.engine":
            profile = MatchProfile.load(Path(args[args.index("--profile") + 1]))
            candidates = read_reports([Path(a) for a in args[:args.index("--profile")]])
            ids = list(dict.fromkeys(int(c["external_job_id"]) for c in candidates))
            verified = verify_candidates(candidates, profile, ATSClient(
                int(args[args.index("--max-requests") + 1]),
                opener=FakeOpener([gh_payload(id=n) for n in ids])))
            out.write_text(json.dumps(verified))
        elif module == "persistence.importer" and "--lifecycle-output" in args:
            payload = read_report(Path(args[0]))
            rows = [{**{key: r[key] for key in ("provider", "board", "external_job_id")},
                     "tag": "new" if r["verification_status"] == "published" else "unavailable"}
                    for r in payload["jobs"]]
            Path(args[args.index("--lifecycle-output") + 1]).write_text(json.dumps(lifecycle_document(payload, rows)))
        return 0

    def run_main(self, extra=None, *, mock=None, key=True):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "synthetic-key"} if key else {}, clear=True):
            with patch("automation.runner.run_module", side_effect=mock or self.fake_module):
                with patch("automation.runner.shutil.which", return_value="psql"):
                    with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                        return runner.main(self.args + (extra or []))

    def summaries(self):
        return [json.loads(p.read_text()) for p in self.root.glob("*/run-summary.json")]

    def test_optional_jooble_missing_key_does_not_change_main_run(self):
        self.assertEqual(self.run_main(["--jooble", "--no-import"]), 0)
        report = self.summaries()[0]
        self.assertEqual(report["stages"]["jooble"], "skipped")
        self.assertEqual(report["jooble"]["queries_attempted"], 0)
        self.assertFalse(any(call[0] == "discovery.jooble" for call in self.calls))

    def test_jooble_official_candidate_deduped_and_portal_leads_excluded(self):
        from discovery import jooble
        def fake(module, args, **kwargs):
            if module == "discovery.jooble":
                self.assertEqual(kwargs.get("search_key"), "JOOBLE_API_KEY")
                from discovery.engine import SearchQuery
                rows = [
                    {"id": 1, "link": greenhouse()["source_url"], "title": "Backend Engineer"},
                    {"id": 2, "link": "https://in.jooble.org/jdp/2", "title": "Java Developer"},
                ]
                report = jooble.collect(lambda q: rows, jooble.query_plan()[:1])
                Path(args[args.index("--output") + 1]).write_text(json.dumps(report))
                return 0
            return self.fake_module(module, args, **kwargs)
        with patch.dict(os.environ, {"TAVILY_API_KEY": "test", "JOOBLE_API_KEY": "test-jooble"}, clear=True):
            with patch("automation.runner.run_module", side_effect=fake), patch("sys.stdout", new=io.StringIO()):
                code = runner.main(self.args + ["--jooble", "--jooble-max-queries", "1", "--no-import"])
        self.assertEqual(code, 0)
        report = self.summaries()[0]
        self.assertEqual(report["jooble"]["lead_count"], 1)
        self.assertEqual(report["verification"]["duplicates_removed"], 1)
        self.assertEqual(len(report["shortlist"]), 1)
        self.assertNotIn("in.jooble.org", json.dumps(report["shortlist"]))

    def test_dry_run_no_credentials_or_writes(self):
        self.assertEqual(self.run_main(["--dry-run", "--no-import"], key=False), 0)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.calls)

    def test_telegram_opt_in_dry_run_without_credentials(self):
        with patch("automation.runner.telegram.send_digest") as send:
            self.assertEqual(self.run_main(["--dry-run", "--no-import", "--telegram"], key=False), 0)
            send.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_telegram_success_after_import(self):
        with patch("automation.runner.telegram.credentials", return_value=("synthetic", 123)):
            with patch("automation.runner.telegram.send_digest", return_value=42) as send, \
                 patch("automation.runner.telegram.send_csv", return_value=43) as upload:
                self.assertEqual(self.run_main(["--database", "exampledb", "--telegram"]), 0)
        send.assert_called_once()
        upload.assert_called_once()
        s = self.summaries()[0]
        self.assertEqual(s["stages"]["import"], "completed")
        csv_path = Path(s["reports"]["shortlist_csv"])
        upload.assert_called_once_with(csv_path)
        self.assertTrue(csv_path.exists())
        self.assertEqual(s["notification"]["status"], "accepted")
        self.assertEqual(s["notification"]["message_id"], 42)
        self.assertEqual(s["notification"]["attachment"], {"status": "accepted", "filename": csv_path.name, "message_id": 43})
        rows = list(csv.DictReader(io.StringIO(csv_path.read_text(encoding="utf-8-sig"))))
        self.assertEqual(len(rows), len(s["shortlist"]))
        self.assertEqual(s["csv_export"]["rows"], len(s["shortlist"]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["Company"], "Example employer")
        self.assertEqual(rows[0]["Required experience (years)"], "1.0")
        self.assertIn("Java", rows[0]["Matched skills"])
        self.assertEqual(rows[0]["Tag"], "New")
        self.assertEqual(s["lifecycle"]["shortlist_counts"], {"new": 1, "updated": 0, "existing": 0})

    def test_history_tags_export_existing_and_no_import_unknown(self):
        def existing(module, args, **kwargs):
            result = self.fake_module(module, args, **kwargs)
            if module == "persistence.importer" and "--lifecycle-output" in args:
                p = Path(args[args.index("--lifecycle-output") + 1])
                doc = json.loads(p.read_text())
                for row in doc["jobs"]:
                    if row["tag"] == "new":
                        row["tag"] = "existing"
                p.write_text(json.dumps(doc))
            return result
        self.assertEqual(self.run_main(["--database", "exampledb"], mock=existing), 0)
        s = self.summaries()[0]
        self.assertEqual(s["shortlist"][0]["tag"], "existing")
        self.assertEqual(s["lifecycle"]["shortlist_counts"]["existing"], 1)
        self.assertIn("No new or updated", runner.telegram.format_digest(s))
        self.assertEqual(s["csv_export"]["rows"], 0)
        rows = list(csv.DictReader(io.StringIO(Path(s["reports"]["shortlist_csv"]).read_text(encoding="utf-8-sig"))))
        self.assertEqual(rows, [])
        self.assertEqual(self.run_main(["--no-import"]), 0)
        pilot = next(x for x in self.summaries() if x["stages"]["import"] == "skipped")
        self.assertEqual(pilot["shortlist"][0]["tag"], "unknown")
        self.assertEqual(pilot["csv_export"]["rows"], 1)

    def test_history_failure_does_not_undo_import_or_label_job_new(self):
        def missing_history(module, args, **kwargs):
            if module == "persistence.importer" and "--lifecycle-output" in args:
                return 2
            return self.fake_module(module, args, **kwargs)
        self.assertEqual(self.run_main(["--database", "exampledb"], mock=missing_history), 2)
        s = self.summaries()[0]
        self.assertEqual(s["stages"]["import"], "completed")
        self.assertEqual(s["lifecycle"]["status"], "unavailable")
        self.assertEqual(s["shortlist"][0]["tag"], "unknown")
        self.assertTrue(Path(s["reports"]["shortlist_csv"]).exists())
        self.assertEqual(s["csv_export"]["rows"], 0)

    def test_csv_send_failure_preserves_acknowledged_digest_and_import(self):
        with patch("automation.runner.telegram.credentials", return_value=("synthetic", 123)), \
             patch("automation.runner.telegram.send_digest", return_value=42) as send, \
             patch("automation.runner.telegram.send_csv", side_effect=runner.telegram.TelegramError(
                   "connection failed", outcome="delivery_unknown")) as upload:
            self.assertEqual(self.run_main(["--database", "exampledb", "--telegram"]), 2)
        send.assert_called_once()
        upload.assert_called_once()
        s = self.summaries()[0]
        self.assertEqual(s["pipeline_status"], "success")
        self.assertEqual(s["status"], "partial")
        self.assertEqual(s["stages"]["import"], "completed")
        self.assertEqual(s["notification"]["status"], "partial")
        self.assertEqual(s["notification"]["message_id"], 42)
        self.assertEqual(s["notification"]["attachment"]["status"], "delivery_unknown")
        self.assertTrue(Path(s["reports"]["shortlist_csv"]).exists())

    def test_telegram_failure_preserves_pipeline_and_reports(self):
        with patch("automation.runner.telegram.credentials", return_value=("synthetic", 123)):
            with patch("automation.runner.telegram.send_digest", side_effect=runner.telegram.TelegramError(
                    "connection failed", outcome="delivery_unknown")) as send, \
                 patch("automation.runner.telegram.send_csv") as upload:
                self.assertEqual(self.run_main(["--database", "exampledb", "--telegram"]), 2)
        send.assert_called_once()
        upload.assert_not_called()
        s = self.summaries()[0]
        self.assertEqual(s["pipeline_status"], "success")
        self.assertEqual(s["status"], "partial")
        self.assertEqual(s["stages"]["import"], "completed")
        self.assertEqual(s["notification"]["status"], "delivery_unknown")
        self.assertEqual(s["notification"]["attachment"]["status"], "not_attempted")
        self.assertTrue(Path(s["reports"]["verification"]).exists())

    def test_neon_preflight_before_discovery_and_forward_config(self):
        extra = ["--database", "exampledb", "--user", "runner", "--host", "ep-example.aws.neon.tech"]
        self.assertEqual(self.run_main(extra), 0)
        self.assertEqual([c[0] for c in self.calls], ["persistence.importer", "discovery.engine",
                                                      "verification.engine", "persistence.importer"])
        self.assertIn("--check-connection", self.calls[0][1])
        for i in (0, 3):
            self.assertIn("ep-example.aws.neon.tech", self.calls[i][1])
            self.assertIn("runner", self.calls[i][1])
        self.assertNotIn("--host", self.calls[1][1])

    def test_neon_dry_run_no_database_or_search(self):
        self.assertEqual(self.run_main(["--database", "exampledb", "--host", "ep-example.aws.neon.tech",
                                        "--dry-run"], key=False), 0)
        self.assertFalse(self.calls)
        self.assertFalse(self.root.exists())

    def test_failed_neon_preflight_stops_search(self):
        def fail_check(module, args, **kwargs):
            self.calls.append((module, args, kwargs))
            return 1
        self.assertEqual(self.run_main(["--database", "exampledb", "--host", "ep-example.aws.neon.tech"],
                                       mock=fail_check), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("--check-connection", self.calls[0][1])
        self.assertFalse(self.root.exists())

    def test_missing_key_prevents_any_stage(self):
        self.assertEqual(self.run_main(["--no-import"], key=False), 1)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.calls)

    def test_pipeline_success_and_rotation(self):
        for _ in range(2):
            self.assertEqual(self.run_main(["--database", "exampledb"]), 0)
        self.assertEqual([c[0] for c in self.calls], ["discovery.engine", "verification.engine", "persistence.importer"] * 2)
        offsets = [a[a.index("--query-offset")+1] for m,a,k in self.calls if m == "discovery.engine"]
        self.assertEqual(offsets, ["0", "1"])
        self.assertEqual(len(self.summaries()), 2)
        self.assertTrue(all(s["stages"]["import"] == "completed" for s in self.summaries()))
        self.assertFalse((self.root / "run.lock").exists())

    def test_non_interactive_preflight_before_discovery(self):
        self.assertEqual(self.run_main(["--database", "exampledb", "--non-interactive"]), 1)
        self.assertFalse(self.calls)

    def test_non_interactive_runner_passes_flag_only_to_import(self):
        passfile = Path(self.temp.name) / "passfile"
        passfile.write_text("synthetic")
        with patch.dict(os.environ, {"TAVILY_API_KEY": "synthetic-key", "PGPASSFILE": str(passfile)}, clear=True):
            with patch("automation.runner.run_module", side_effect=self.fake_module):
                with patch("automation.runner.shutil.which", return_value="psql"):
                    with patch("sys.stdout", new=io.StringIO()):
                        self.assertEqual(runner.main(self.args + ["--database", "exampledb", "--non-interactive"]), 0)
        self.assertNotIn("--non-interactive", self.calls[0][1])
        self.assertNotIn("--non-interactive", self.calls[1][1])
        self.assertIn("--non-interactive", self.calls[2][1])

    def test_no_import_mode(self):
        self.assertEqual(self.run_main(["--no-import"]), 0)
        self.assertEqual([c[0] for c in self.calls], ["discovery.engine", "verification.engine"])
        self.assertEqual(self.summaries()[0]["stages"]["import"], "skipped")
        self.assertTrue(Path(self.summaries()[0]["reports"]["shortlist_csv"]).exists())

    def test_import_failure_preserves_reports_and_advances_completed_search(self):
        def fail_import(module, args, **kwargs):
            if module == "persistence.importer":
                return 1
            return self.fake_module(module, args, **kwargs)
        self.assertEqual(self.run_main(["--database", "exampledb"], mock=fail_import), 1)
        s = self.summaries()[0]
        self.assertEqual(s["status"], "failed")
        self.assertEqual(s["stages"]["import"], "failed")
        self.assertTrue(Path(s["reports"]["verification"]).exists())
        self.assertEqual(json.loads((self.root / "rotation.json").read_text())["next_query_offset"], 1)
        self.assertFalse((self.root / "run.lock").exists())

    def test_discovery_failure_stops_pipeline(self):
        def failed(module, args, **kwargs):
            self.calls.append((module, args, kwargs))
            return 1
        self.assertEqual(self.run_main(["--no-import"], mock=failed), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.summaries()[0]["stages"]["verification"], "not_run")
        self.assertFalse((self.root / "rotation.json").exists())

    def test_partial_discovery_retains_offset_and_still_verifies(self):
        # Use a two-query budget to model one successful and one failed request.
        self.args[self.args.index("--max-queries")+1] = "2"
        def realistic_partial(module, args, **kwargs):
            if module != "discovery.engine":
                return self.fake_module(module, args, **kwargs)
            self.fake_module(module, args, **kwargs)
            out = Path(args[args.index("--output")+1])
            report = json.loads(out.read_text())
            report.update(status="partial", queries_planned=2, queries_attempted=2,
                          queries_completed=1, next_query_offset=2)
            out.write_text(json.dumps(report))
            return 2
        self.assertEqual(self.run_main(["--no-import"], mock=realistic_partial), 2)
        self.assertEqual(self.summaries()[0]["next_query_offset"], 0)
        self.assertFalse((self.root / "rotation.json").exists())

    def test_partial_verification_preserves_report_and_imports_definitive_records(self):
        from urllib.error import URLError
        def partial_verify(module, args, **kwargs):
            if module != "verification.engine":
                return self.fake_module(module, args, **kwargs)
            self.calls.append((module, args, kwargs))
            profile = MatchProfile.load(Path(args[args.index("--profile") + 1]))
            report = verify_candidates([greenhouse()], profile,
                                       ATSClient(opener=FakeOpener([URLError("synthetic network error")])))
            Path(args[args.index("--output") + 1]).write_text(json.dumps(report))
            return 2
        self.assertEqual(self.run_main(["--database", "exampledb"], mock=partial_verify), 2)
        s = self.summaries()[0]
        self.assertEqual(s["stages"]["verification"], "partial")
        self.assertEqual(s["stages"]["import"], "completed")
        self.assertEqual(s["verification"]["definitive_records"], 0)
        self.assertEqual(s["verification"]["skipped_records"], 1)

    def test_lock_blocks_other_runs(self):
        self.root.mkdir()
        (self.root / "run.lock").write_text("active")
        self.assertEqual(self.run_main(["--no-import"]), 1)
        self.assertFalse(self.calls)
        self.assertTrue((self.root / "run.lock").exists())

    def test_hybrid_dry_run_no_network_or_writes(self):
        self.assertEqual(self.run_main(["--company-monitor", "--dry-run", "--no-import"], key=False), 0)
        self.assertFalse(self.root.exists())
        self.assertFalse(self.calls)

    def test_remote_opt_in_keeps_all_local_and_remote_scopes(self):
        profile = runner.Profile(("Software Engineer I",), ("Bengaluru India",),
                                 ("greenhouse", "lever", "ashby"), max_queries=3)
        match_profile = MatchProfile(1.7, .5, ("Bengaluru",), "IN", True, ("Java",), ())
        effective = runner.include_remote(profile, match_profile)
        self.assertEqual(effective.max_queries, 6)
        planned = runner.generate_queries(effective)
        self.assertEqual(len(planned), 6)
        self.assertEqual({q.scope for q in planned if q.location == "Bengaluru India"}, set(profile.scopes))
        self.assertEqual({q.scope for q in planned if q.location == "Remote India or worldwide"}, set(profile.scopes))
        self.assertEqual(runner.include_remote(effective, match_profile), effective)
        self.assertNotEqual(runner.fingerprint(profile), runner.fingerprint(effective))
        for country, allowed in [("CA", True), ("IN", False)]:
            with self.assertRaises(ValueError):
                runner.include_remote(profile, MatchProfile(1.7, .5, ("Bengaluru",), country, allowed, ("Java",), ()))

    def test_remote_dry_run_is_offline_and_bounded(self):
        profile_path = Path(self.temp.name) / "remote-discovery.json"
        profile_path.write_text(json.dumps({
            "roles": ["Software Engineer I"], "locations": ["Bengaluru India"],
            "scopes": ["greenhouse", "lever", "ashby"], "country": "IN", "max_queries": 3}))
        match_path = Path(self.temp.name) / "remote-verification.json"
        match_path.write_text(json.dumps({
            "experience_years": 1.7, "locations": ["Bengaluru"], "country": "IN",
            "allow_remote_in_country": True, "preferred_skills": ["Java"], "excluded_boards": []}))
        with patch.dict(os.environ, {}, clear=True), patch("automation.runner.run_module") as child:
            with patch("sys.stdout", new=io.StringIO()) as output:
                code = runner.main(["--discovery-profile", str(profile_path), "--verification-profile", str(match_path),
                                    "--reports-dir", str(self.root), "--include-remote", "--company-monitor",
                                    "--max-queries", "6", "--max-requests", "100", "--no-import", "--dry-run"])
            child.assert_not_called()
        self.assertEqual(code, 0)
        plan = json.loads(output.getvalue())
        self.assertEqual(plan["queries_planned"], 6)
        self.assertEqual(plan["max_ats_requests"], 100)
        self.assertEqual(plan["company_monitor"]["boards_planned"], 79)
        self.assertEqual(plan["company_monitor"]["board_request_limit"], 140)
        self.assertEqual(plan["company_monitor"]["tavily_credits_used"], 0)
        self.assertEqual(sum("Remote India or worldwide" == q["location"] for q in plan["queries"]), 3)
        self.assertFalse(self.root.exists())

    def test_hybrid_combines_and_deduplicates_before_single_import(self):
        self.assertEqual(self.run_main(self.hybrid + ["--database", "exampledb"]), 0)
        self.assertEqual([c[0] for c in self.calls], ["discovery.company_monitor", "discovery.engine",
                                                     "verification.engine", "persistence.importer"])
        args = self.calls[2][1]
        self.assertEqual([Path(x).name for x in args[:2]], ["company-discovery.json", "discovery.json"])
        s = self.summaries()[0]
        self.assertEqual(s["company_discovery"]["candidate_count"], 2)
        self.assertEqual(s["company_discovery"]["boards_completed"], 1)
        self.assertEqual(s["company_discovery"]["connector_pending"], 1)
        self.assertEqual(s["verification"]["input_records"], 2)
        self.assertEqual(s["verification"]["duplicates_removed"], 1)
        self.assertEqual(s["verification"]["ats_requests_attempted"], 2)
        self.assertEqual(s["stages"]["import"], "completed")

    def test_hybrid_web_failure_keeps_company_results_and_offset(self):
        def fail_web(module, args, **kwargs):
            if module == "discovery.engine":
                self.calls.append((module, args, kwargs))
                return 1
            return self.fake_module(module, args, **kwargs)
        self.assertEqual(self.run_main(self.hybrid + ["--no-import"], mock=fail_web, key=False), 2)
        s = self.summaries()[0]
        self.assertEqual(s["stages"]["discovery"], "failed")
        self.assertEqual(s["stages"]["company_discovery"], "success")
        self.assertEqual(s["verification"]["input_records"], 2)
        self.assertFalse((self.root / "rotation.json").exists())

    def test_hybrid_company_failure_keeps_web_results(self):
        def fail_company(module, args, **kwargs):
            if module == "discovery.company_monitor":
                self.calls.append((module, args, kwargs))
                return 1
            return self.fake_module(module, args, **kwargs)
        self.assertEqual(self.run_main(self.hybrid + ["--no-import"], mock=fail_company), 2)
        s = self.summaries()[0]
        self.assertEqual(s["stages"]["company_discovery"], "failed")
        self.assertEqual(s["stages"]["discovery"], "success")
        self.assertEqual(s["verification"]["input_records"], 1)
        self.assertTrue((self.root / "rotation.json").exists())

    def test_hybrid_both_sources_fail_no_verify_or_import(self):
        def fail_sources(module, args, **kwargs):
            self.calls.append((module, args, kwargs))
            return 1
        self.assertEqual(self.run_main(self.hybrid + ["--no-import"], mock=fail_sources), 1)
        self.assertEqual([c[0] for c in self.calls], ["discovery.company_monitor", "discovery.engine"])
        self.assertEqual(self.summaries()[0]["stages"]["verification"], "not_run")

    def test_hybrid_candidate_cap_is_partial(self):
        self.assertEqual(self.run_main(self.hybrid + ["--company-max-candidates", "1", "--no-import"]), 2)
        s = self.summaries()[0]
        self.assertEqual(s["stages"]["company_discovery"], "partial")
        self.assertTrue(s["company_discovery"]["candidate_limit_reached"])
        self.assertEqual(s["company_discovery"]["eligible_candidates"], 2)

    def test_hybrid_inconsistent_company_report_fails_closed(self):
        def tamper(module, args, **kwargs):
            code = self.fake_module(module, args, **kwargs)
            if module == "discovery.company_monitor":
                path = Path(args[args.index("--output") + 1])
                report = json.loads(path.read_text())
                report["boards_completed"] = 99
                path.write_text(json.dumps(report))
            return code
        self.assertEqual(self.run_main(self.hybrid + ["--no-import"], mock=tamper), 1)
        self.assertEqual([c[0] for c in self.calls], ["discovery.company_monitor"])

    def test_child_env_contains_only_selected_credentials(self):
        with patch.dict(os.environ, {"TAVILY_API_KEY":"fake", "EXA_API_KEY":"fake", "PGPASSWORD":"fake", "PATH":"x"}, clear=True):
            with patch("automation.runner.subprocess.run") as child:
                child.return_value.returncode = 0
                runner.run_module("discovery.engine", [], search_key="TAVILY_API_KEY")
                env = child.call_args.kwargs["env"]
                self.assertIn("TAVILY_API_KEY", env)
                self.assertNotIn("EXA_API_KEY", env)
                self.assertNotIn("PGPASSWORD", env)
                runner.run_module("verification.engine", [])
                env = child.call_args.kwargs["env"]
                self.assertNotIn("TAVILY_API_KEY", env)
                self.assertNotIn("PGPASSWORD", env)
                runner.run_module("persistence.importer", [])
                env = child.call_args.kwargs["env"]
                self.assertNotIn("TAVILY_API_KEY", env)

if __name__ == "__main__":
    unittest.main()
