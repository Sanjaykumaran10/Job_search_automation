"""Offline orchestration tests with mocked child processes and temporary reports."""
import io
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
from verification.engine import verify_candidates


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "reports"
        self.args = ["--discovery-profile", str(DISCOVERY_PROFILE),
                     "--verification-profile", str(MATCH_PROFILE),
                     "--reports-dir", str(self.root), "--max-queries", "1", "--max-requests", "2"]
        self.calls = []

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
        elif module == "verification.engine":
            profile = MatchProfile.load(Path(args[args.index("--profile") + 1]))
            verified = verify_candidates([greenhouse()], profile, ATSClient(opener=FakeOpener([gh_payload()])))
            out.write_text(json.dumps(verified))
        return 0

    def run_main(self, extra=None, *, mock=None, key=True):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "synthetic-key"} if key else {}, clear=True):
            with patch("automation.runner.run_module", side_effect=mock or self.fake_module):
                with patch("automation.runner.shutil.which", return_value="psql"):
                    with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                        return runner.main(self.args + (extra or []))

    def summaries(self):
        return [json.loads(p.read_text()) for p in self.root.glob("*/run-summary.json")]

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
            with patch("automation.runner.telegram.send_digest", return_value=42) as send:
                self.assertEqual(self.run_main(["--database", "exampledb", "--telegram"]), 0)
        send.assert_called_once()
        s = self.summaries()[0]
        self.assertEqual(s["stages"]["import"], "completed")
        self.assertEqual(s["notification"], {"channel": "telegram", "status": "accepted", "message_id": 42})

    def test_telegram_failure_preserves_pipeline_and_reports(self):
        with patch("automation.runner.telegram.credentials", return_value=("synthetic", 123)):
            with patch("automation.runner.telegram.send_digest", side_effect=runner.telegram.TelegramError(
                    "connection failed", outcome="delivery_unknown")) as send:
                self.assertEqual(self.run_main(["--database", "exampledb", "--telegram"]), 2)
        send.assert_called_once()
        s = self.summaries()[0]
        self.assertEqual(s["pipeline_status"], "success")
        self.assertEqual(s["status"], "partial")
        self.assertEqual(s["stages"]["import"], "completed")
        self.assertEqual(s["notification"]["status"], "delivery_unknown")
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
