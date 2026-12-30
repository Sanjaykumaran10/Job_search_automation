"""Offline tests for validated reports and safe local import script rendering."""
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from persistence.importer import (canonical, main, prepare, render_script, lifecycle_document,
                                  read_lifecycle, LIFECYCLE_PREFIX)
from test_verification import FakeOpener, greenhouse, lever, web, gh_payload
from verification.ats import ATSClient
from verification.engine import verify_candidates
from verification.matching import DEFAULT_PROFILE, MatchProfile
from urllib.error import HTTPError


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        profile = MatchProfile.load(DEFAULT_PROFILE)
        self.report = verify_candidates(
            [greenhouse(), greenhouse(job="456"), lever("example-aggregator"), web()],
            profile, ATSClient(opener=FakeOpener([gh_payload(), HTTPError("https://example.org", 404, "missing", {}, None)])))

    def test_only_definitive_statuses_imported(self):
        p = prepare(self.report)
        self.assertEqual(p["counts"]["input_records"], 4)
        self.assertEqual(p["counts"]["definitive_records"], 2)
        self.assertEqual(p["counts"]["skipped_records"], 2)
        self.assertEqual({r["verification_status"] for r in p["jobs"]}, {"published", "not_found"})

    def test_same_content_has_stable_id_and_order(self):
        a = prepare(self.report)
        self.report["jobs"].reverse()
        b = prepare(self.report)
        self.assertEqual(a["batch_id"], b["batch_id"])
        self.assertEqual(a["jobs"], b["jobs"])

    def test_lifecycle_coverage_and_status_validation(self):
        payload = prepare(self.report)
        rows = [{**{key: r[key] for key in ("provider", "board", "external_job_id")},
                 "tag": "existing" if r["verification_status"] == "published" else "closed"}
                for r in payload["jobs"]]
        doc = lifecycle_document(payload, rows)
        self.assertEqual(doc["batch_id"], payload["batch_id"])
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tags.json"
            p.write_text(json.dumps(doc))
            self.assertEqual(read_lifecycle(p, payload), doc)
            p.write_text(json.dumps({**doc, "batch_id": "bad"}))
            with self.assertRaises(ValueError):
                read_lifecycle(p, payload)
        for invalid in (rows[:1], rows[:1] * 2, [{**rows[0], "tag": "unknown"}, rows[1]],
                        [{**rows[0], "external_job_id": "wrong"}, rows[1]]):
            with self.assertRaises(ValueError):
                lifecycle_document(payload, invalid)
        sql = render_script(payload, with_lifecycle=True)
        self.assertIn("c.checked_at < r.checked_at", sql)
        self.assertLess(sql.index(LIFECYCLE_PREFIX), sql.index("COMMIT;"))
        self.assertNotIn(LIFECYCLE_PREFIX, render_script(payload))

    def test_import_lifecycle_saves_tags_only_after_commit_ack(self):
        payload = prepare(self.report)
        rows = [{**{key: r[key] for key in ("provider", "board", "external_job_id")},
                 "tag": "new" if r["verification_status"] == "published" else "unavailable"}
                for r in payload["jobs"]]
        with tempfile.TemporaryDirectory() as d:
            p, out = Path(d) / "report.json", Path(d) / "lifecycle.json"
            p.write_text(json.dumps(self.report))
            def fake_run(cmd, **kwargs):
                self.assertIn("-A", cmd)
                self.assertIn("-t", cmd)
                self.assertIn(LIFECYCLE_PREFIX, Path(cmd[-1]).read_text())
                return type("Result", (), {"returncode": 0, "stdout": "imported|2\n" + LIFECYCLE_PREFIX + json.dumps(rows)})()
            with patch("persistence.importer.shutil.which", return_value="psql"), \
                 patch("persistence.importer.subprocess.run", side_effect=fake_run), patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(main([str(p), "--database", "localdb", "--lifecycle-output", str(out)]), 0)
            self.assertEqual(read_lifecycle(out, payload), lifecycle_document(payload, rows))
            out.unlink()
            with patch("persistence.importer.shutil.which", return_value="psql"), \
                 patch("persistence.importer.subprocess.run") as run, patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                run.return_value.returncode = 0
                run.return_value.stdout = "imported|2\n"
                self.assertEqual(main([str(p), "--database", "localdb", "--lifecycle-output", str(out)]), 2)
                self.assertFalse(out.exists())

    def test_reassessment_keeps_original_observation_time(self):
        a = prepare(self.report)
        self.report["mode"] = "reassessment"
        self.report["reassessed_at"] = "2099-01-01T00:00:00+00:00"
        b = prepare(self.report)
        self.assertEqual(a["checked_at"], b["checked_at"])
        self.assertNotEqual(a["assessed_at"], b["assessed_at"])
        self.assertNotEqual(a["batch_id"], b["batch_id"])
        self.assertEqual(a["jobs"], b["jobs"])

    def test_rejects_wrong_input_and_inconsistent_counts(self):
        for invalid in ({**self.report, "mode": "dry_run"},
                        {**self.report, "decision_counts": {"filtered": 99}},
                        {**self.report, "checked_at": "not-a-date"},
                        {**self.report, "mode": "reassessment", "reassessed_at": "2000-01-01T00:00:00+00:00"}):
            with self.assertRaises(ValueError):
                prepare(invalid)

    def test_rejects_identity_mismatch(self):
        self.report["jobs"][0]["external_job_id"] = "999"
        with self.assertRaises(ValueError):
            prepare(self.report)

    def test_dollar_quote_payload_is_data_only(self):
        self.report["jobs"][0]["posting"]["description"] = "A quote ' and \\n\\\\q; DROP TABLE example; $payload_test$"
        payload = prepare(self.report)
        sql = render_script(payload)
        match = re.search(r"INSERT INTO ji_payload VALUES \((\$payload_[0-9a-f]+\$)(.*?)\1::jsonb\);", sql, re.S)
        self.assertIsNotNone(match)
        self.assertEqual(json.loads(match.group(2)), payload)
        self.assertEqual(sql.count(match.group(1)), 2)
        self.assertNotIn("@@PAYLOAD@@", sql)

    def test_dry_run_never_starts_psql(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "report.json"
            p.write_text(json.dumps(self.report))
            with patch("persistence.importer.subprocess.run", side_effect=AssertionError("no psql")):
                with patch("sys.stdout", new=io.StringIO()):
                    self.assertEqual(main([str(p), "--dry-run"]), 0)

    def test_local_import_uses_existing_psql_without_password_argument(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "report.json"
            p.write_text(json.dumps(self.report))
            def fake_run(cmd, **kwargs):
                self.assertIn("-W", cmd)
                self.assertIn("-X", cmd)
                self.assertNotIn("password", " ".join(cmd).lower())
                self.assertIn("localdb", cmd)
                self.assertTrue(Path(cmd[-1]).is_file())
                self.assertIn("BEGIN;", Path(cmd[-1]).read_text())
                return type("Result", (), {"returncode": 0})()
            with patch("persistence.importer.shutil.which", return_value="psql"):
                with patch("persistence.importer.subprocess.run", side_effect=fake_run):
                    with patch("sys.stdout", new=io.StringIO()):
                        self.assertEqual(main([str(p), "--database", "localdb"]), 0)

    def test_non_interactive_requires_explicit_password_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "report.json"
            p.write_text(json.dumps(self.report))
            with patch.dict(os.environ, {}, clear=True), patch("persistence.importer.shutil.which", return_value="psql"):
                with patch("persistence.importer.subprocess.run", side_effect=AssertionError("no database")):
                    with patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                        self.assertEqual(main([str(p), "--database", "localdb", "--non-interactive"]), 1)

    def test_non_interactive_never_prompts_or_uses_password_environment(self):
        with tempfile.TemporaryDirectory() as d:
            p, passfile = Path(d) / "report.json", Path(d) / "passfile"
            p.write_text(json.dumps(self.report))
            passfile.write_text("synthetic only")
            def fake_run(cmd, **kwargs):
                self.assertIn("-w", cmd)
                self.assertNotIn("-W", cmd)
                self.assertNotIn("PGPASSWORD", kwargs["env"])
                self.assertEqual(kwargs["env"]["PGPASSFILE"], str(passfile))
                return type("Result", (), {"returncode": 0})()
            with patch.dict(os.environ, {"PGPASSFILE": str(passfile), "PGPASSWORD": "synthetic"}):
                with patch("persistence.importer.shutil.which", return_value="psql"), patch("persistence.importer.subprocess.run", side_effect=fake_run):
                    with patch("sys.stdout", new=io.StringIO()):
                        self.assertEqual(main([str(p), "--database", "localdb", "--non-interactive"]), 0)

    def test_neon_requires_verified_tls_and_ignores_alternative_destination(self):
        host = "ep-example.ab.aws.neon.tech"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "report.json"
            p.write_text(json.dumps(self.report))
            with patch.dict(os.environ, {"PGSSLMODE": "disable", "PGHOSTADDR": "192.0.2.1",
                                         "PGSERVICE": "wrong", "PGOPTIONS": "-c role=wrong"}, clear=True):
                with patch("persistence.importer.shutil.which", return_value="psql"):
                    with patch("persistence.importer.subprocess.run") as run, patch("sys.stdout", new=io.StringIO()):
                        run.return_value.returncode = 0
                        self.assertEqual(main([str(p), "--host", host, "--database", "exampledb", "--user", "runner"]), 0)
            args, env = run.call_args.args[0], run.call_args.kwargs["env"]
            self.assertIn(host, args)
            self.assertEqual(env["PGSSLMODE"], "verify-full")
            self.assertEqual(env["PGSSLROOTCERT"], "system")
            self.assertEqual(env["PGCHANNELBINDING"], "require")
            self.assertNotIn("PGHOSTADDR", env)
            self.assertNotIn("PGSERVICE", env)
            self.assertNotIn("PGOPTIONS", env)

    def test_reject_untrusted_or_pooled_host_and_bad_ca(self):
        with patch("persistence.importer.subprocess.run") as run, patch("sys.stderr", new=io.StringIO()):
            for args in (["--host", "example.org"],
                         ["--host", "ep-example-pooler.aws.neon.tech"],
                         ["--host", "ep-example.aws.neon.tech", "--port", "1234"],
                         ["--host", "ep-example.aws.neon.tech", "--ssl-root-cert", "/no-such-ca-test"]):
                self.assertEqual(main(["--check-connection", "--database", "db"] + args), 1)
            run.assert_not_called()

    def test_neon_check_connection_uses_custom_ca_and_no_import(self):
        with tempfile.TemporaryDirectory() as d:
            ca = Path(d) / "ca.pem"
            ca.write_text("synthetic test fixture")
            with patch("persistence.importer.shutil.which", return_value="psql"):
                with patch("persistence.importer.subprocess.run") as run:
                    run.return_value.returncode = 0
                    self.assertEqual(main(["--check-connection", "--database", "db", "--user", "runner",
                                           "--host", "ep-example.aws.neon.tech", "--ssl-root-cert", str(ca)]), 0)
            args, env = run.call_args.args[0], run.call_args.kwargs["env"]
            self.assertEqual(env["PGSSLROOTCERT"], str(ca))
            self.assertIn("-c", args)
            self.assertNotIn("-f", args)
            self.assertIn("has_table_privilege", args[-1])
            self.assertNotIn("INSERT INTO", args[-1])

    def test_null_bytes_rejected_before_database(self):
        with self.assertRaises(ValueError):
            canonical({"x": "\x00"})


if __name__ == "__main__":
    unittest.main()
