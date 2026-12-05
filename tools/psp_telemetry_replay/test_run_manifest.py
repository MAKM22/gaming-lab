import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import replay_observations
import run_manifest

ROOT = Path(__file__).resolve().parent


class ManifestRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("schema_v1.json", "mock_observations_v1.json", "fixture_output_legacy_v1.json"):
            shutil.copyfile(ROOT / name, self.root / name)
        self.manifest = json.loads((ROOT / "manifests" / "legacy_percentage.json").read_text(encoding="utf-8"))
        self.suite = [{"manifest": "case.json", "golden": "fixture_output_legacy_v1.json"}]

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding="utf-8")

    def run_cases(self):
        self.write("case.json", self.manifest)
        self.write("suite.json", self.suite)
        return run_manifest.run_suite(self.root / "suite.json")

    def test_bundled_suite_and_cli(self):
        result = subprocess.run([sys.executable, str(ROOT / "run_manifest.py")],
                                text=True, capture_output=True, check=True)
        self.assertIn("5 passed, 0 failed, 3 skipped", result.stdout)
        self.assertEqual(result.stdout.count("SKIP "), 3)
        self.assertIn("SKIP enhanced-overlapping-reasons: enhanced replay unavailable", result.stdout)

    def test_golden_and_expected_mismatches_fail(self):
        self.assertEqual(self.run_cases()[0][1], "PASS")
        self.manifest["expected"]["classification"] = "NEGATIVE_BALANCE_DISCREPANCY"
        self.assertEqual(self.run_cases()[0][1], "FAIL")
        self.manifest["expected"]["classification"] = "POSITIVE_UNACCOUNTED_POWER"
        golden = json.loads((self.root / "fixture_output_legacy_v1.json").read_text(encoding="utf-8"))
        golden["session_id"] = "wrong"
        self.write("fixture_output_legacy_v1.json", golden)
        self.assertEqual(self.run_cases()[0][1], "FAIL")

    def test_stage_validation_and_no_skip_for_invalid_enhanced_input(self):
        self.suite[0].pop("golden")
        document = json.loads((self.root / "mock_observations_v1.json").read_text(encoding="utf-8"))
        document["schema_version"] = 2
        self.write("mock_observations_v1.json", document)
        self.manifest["expected"] = {"outcome": "validation_error", "error_stage": "schema"}
        self.assertEqual(self.run_cases()[0][1], "PASS")
        self.manifest["expected"]["error_stage"] = "replay"
        self.assertEqual(self.run_cases()[0][1], "FAIL")
        document["schema_version"] = 1.0
        self.write("mock_observations_v1.json", document)
        self.assertEqual(self.run_cases()[0][1], "PASS")
        self.manifest["output_mode"] = "enhanced"
        self.manifest["expected"] = {"outcome": "replay", "classification": "INDETERMINATE",
                                     "balance_interval_w": None, "reason_codes": ["MISSING_UNCERTAINTY"]}
        self.assertEqual(self.run_cases()[0][1], "FAIL")

    def test_unavailable_enhanced_and_exact_reason_codes(self):
        self.suite[0].pop("golden")
        self.manifest["output_mode"] = "enhanced"
        self.manifest["input_file"] = "input_missing.json"
        shutil.copyfile(ROOT / "manifests" / "input_missing.json", self.root / "input_missing.json")
        self.manifest["expected"] = {"outcome": "replay", "classification": "INDETERMINATE",
                                     "balance_interval_w": None, "reason_codes": ["MISSING_UNCERTAINTY"]}
        self.assertEqual(self.run_cases()[0][1:], ("SKIP", "enhanced replay unavailable"))

        def enhanced(document):
            result = replay_observations.replay(document)
            result["observations"][0]["power"]["reason_codes"] = ["MISSING_UNCERTAINTY"]
            return result

        with mock.patch.object(replay_observations, "replay_enhanced", enhanced, create=True):
            self.assertEqual(self.run_cases()[0][1], "PASS")
            self.manifest["expected"]["reason_codes"].append("SKEW_LIMIT_EXCEEDED")
            self.assertEqual(self.run_cases()[0][1], "FAIL")
            self.manifest["expected"]["reason_codes"].pop()
            self.manifest["expected"]["classification"] = "CONSISTENT_WITH_ZERO"
            self.manifest["expected"]["balance_interval_w"] = [0.0, 1.0]
            self.manifest["expected"].pop("reason_codes")
            self.assertEqual(self.run_cases()[0][1], "FAIL")
        with mock.patch.object(replay_observations, "replay_enhanced", None, create=True):
            self.assertEqual(self.run_cases()[0][1], "FAIL")

    def test_multiple_reason_codes_are_unordered_but_not_duplicated(self):
        self.suite[0].pop("golden")
        self.manifest = json.loads((ROOT / "manifests" / "enhanced_multiple.json").read_text(encoding="utf-8"))
        self.manifest["input_file"] = "input_multiple.json"
        shutil.copyfile(ROOT / "manifests" / "input_multiple.json", self.root / "input_multiple.json")
        codes = list(reversed(self.manifest["expected"]["reason_codes"]))

        def enhanced(document):
            result = replay_observations.replay(document)
            power = result["observations"][0]["power"]
            self.assertEqual(len(power["indeterminate_reasons"]), 4)
            power["reason_codes"] = codes
            return result

        with mock.patch.object(replay_observations, "replay_enhanced", enhanced, create=True):
            self.assertEqual(self.run_cases()[0][1], "PASS")
            codes.append(codes[0])
            self.assertEqual(self.run_cases()[0][1], "FAIL")

    def test_invalid_manifests_duplicate_ids_and_paths(self):
        for path in ("../outside.json", "C:/outside.json", "\\\\server\\share\\input.json", "dir\\input.json"):
            with self.subTest(path=path):
                self.manifest["input_file"] = path
                with self.assertRaises(run_manifest.CaseError):
                    self.run_cases()
        self.manifest["input_file"] = "mock_observations_v1.json"
        self.suite.append(copy.deepcopy(self.suite[0]))
        with self.assertRaisesRegex(run_manifest.CaseError, "duplicate case_id"):
            self.run_cases()
        self.suite.pop()
        self.manifest["unexpected"] = True
        with self.assertRaisesRegex(run_manifest.CaseError, "invalid manifest"):
            self.run_cases()

    def test_bad_interval_and_tolerances_fail_without_enhanced_skip(self):
        self.manifest["expected"]["balance_interval_w"] = [2.0, 1.0]
        self.assertEqual(self.run_cases()[0][1], "FAIL")
        self.manifest["expected"]["balance_interval_w"] = [1.77946, 1.97454]
        self.manifest["comparison"]["absolute_tolerance"] = 10**400
        self.assertEqual(self.run_cases()[0][1], "FAIL")

    def test_cli_mismatch_returns_nonzero(self):
        self.manifest["expected"]["classification"] = "NEGATIVE_BALANCE_DISCREPANCY"
        self.write("case.json", self.manifest)
        self.write("suite.json", self.suite)
        process = subprocess.run([sys.executable, str(ROOT / "run_manifest.py"), str(self.root / "suite.json")],
                                 text=True, capture_output=True)
        self.assertEqual(process.returncode, 1)
        self.assertIn("FAIL legacy-percentage", process.stdout)

    def test_symlink_escape_is_rejected(self):
        link = self.root / "outside"
        try:
            link.symlink_to(ROOT, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt":
                self.skipTest(f"symlink unavailable: {exc}")
            env = dict(os.environ, REPLAY_TEST_LINK=str(link), REPLAY_TEST_TARGET=str(ROOT))
            process = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:REPLAY_TEST_LINK -Target $env:REPLAY_TEST_TARGET | Out-Null"],
                env=env, capture_output=True, text=True,
            )
            if process.returncode:
                self.skipTest(f"symlink and junction unavailable: {process.stderr.strip()}")
        self.manifest["input_file"] = "outside/mock_observations_v1.json"
        with self.assertRaisesRegex(run_manifest.CaseError, "escapes"):
            self.run_cases()

    def test_numeric_validation_and_exact_types(self):
        for value in (float("inf"), float("nan"), -1, 10**400):
            with self.subTest(value=value):
                with self.assertRaises(run_manifest.CaseError):
                    run_manifest._tolerance(value)
        for interval in ([2.0, 1.0], [0, float("inf")], [True, 1]):
            with self.subTest(interval=interval), self.assertRaises(run_manifest.CaseError):
                run_manifest._interval(interval)
        run_manifest._compare([1.0 + 1e-13, True], [1.0, True], 1e-12, 1e-12)
        for actual, expected in ((1, 1.0), (True, 1), (1.01, 1.0)):
            with self.subTest(actual=actual), self.assertRaises(run_manifest.CaseError):
                run_manifest._compare(actual, expected, 1e-12, 1e-12)

    def test_bad_json_and_schema_are_not_skipped(self):
        self.write("suite.json", self.suite)
        (self.root / "case.json").write_text('{"case_id":"a","case_id":"b"}', encoding="utf-8")
        with self.assertRaisesRegex(run_manifest.CaseError, "duplicate JSON key"):
            run_manifest.run_suite(self.root / "suite.json")
        self.write("case.json", self.manifest)
        (self.root / "mock_observations_v1.json").write_text('{"x": 1e999}', encoding="utf-8")
        with self.assertRaisesRegex(run_manifest.CaseError, "finite"):
            run_manifest.run_suite(self.root / "suite.json")
        self.write("mock_observations_v1.json", {})
        self.write("schema_v1.json", {})
        with self.assertRaisesRegex(run_manifest.CaseError, "bundled"):
            run_manifest.run_suite(self.root / "suite.json")


if __name__ == "__main__":
    unittest.main()
