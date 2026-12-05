"""Run a suite of v1 replay manifests without accessing hardware."""

import argparse
import json
import math
from pathlib import Path, PureWindowsPath
import sys

try:
    import jsonschema
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema":
        raise
    raise SystemExit('Install the required dependency: python -m pip install "jsonschema[format]"') from exc

import replay_observations

ROOT = Path(__file__).resolve().parent


class CaseError(Exception):
    """A malformed case or mismatch, not an expected input validation error."""


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise CaseError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _constant(value):
    raise CaseError(f"non-standard JSON number: {value}")


def _finite_json(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise CaseError("JSON numbers must be finite")
    if isinstance(value, dict):
        for item in value.values():
            _finite_json(item)
    elif isinstance(value, list):
        for item in value:
            _finite_json(item)


def _load(path):
    try:
        with path.open(encoding="utf-8") as file:
            value = json.load(file, object_pairs_hook=_pairs, parse_constant=_constant)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CaseError(f"cannot load {path.name}: {exc}") from exc
    _finite_json(value)
    return value


def _path(root, name):
    if not isinstance(name, str) or not name.strip():
        raise CaseError("file path must be a non-empty string")
    windows = PureWindowsPath(name)
    path = Path(name)
    if path.is_absolute() or windows.is_absolute() or windows.drive or "\\" in name:
        raise CaseError(f"path must be relative and use forward slashes: {name!r}")
    try:
        resolved = (root / path).resolve()
    except (OSError, RuntimeError) as exc:
        raise CaseError(f"cannot resolve path {name!r}: {exc}") from exc
    if not resolved.is_relative_to(root) or resolved == root:
        raise CaseError(f"path escapes suite directory: {name!r}")
    return resolved


def _validator(schema):
    jsonschema.Draft202012Validator.check_schema(schema)
    checker = jsonschema.FormatChecker()
    if "date-time" not in checker.checkers or checker.conforms("not-a-date", "date-time"):
        raise CaseError("date-time validation unavailable; install jsonschema[format]")
    return jsonschema.Draft202012Validator(schema, format_checker=checker)


def _compare(actual, expected, rel, absolute, path="$"):
    if type(actual) is not type(expected):
        raise CaseError(f"{path}: type mismatch ({type(actual).__name__} != {type(expected).__name__})")
    if isinstance(expected, dict):
        if actual.keys() != expected.keys():
            raise CaseError(f"{path}: object keys differ")
        for key in expected:
            _compare(actual[key], expected[key], rel, absolute, f"{path}.{key}")
    elif isinstance(expected, list):
        if len(actual) != len(expected):
            raise CaseError(f"{path}: array lengths differ")
        for index, (a, e) in enumerate(zip(actual, expected)):
            _compare(a, e, rel, absolute, f"{path}[{index}]")
    elif isinstance(expected, float):
        if not math.isfinite(actual) or not math.isclose(actual, expected, rel_tol=rel, abs_tol=absolute):
            raise CaseError(f"{path}: {actual!r} != {expected!r}")
    elif actual != expected:
        raise CaseError(f"{path}: {actual!r} != {expected!r}")


def _tolerance(value):
    try:
        result = float(value)
    except (OverflowError, ValueError, TypeError) as exc:
        raise CaseError("tolerance must be finite and nonnegative") from exc
    if isinstance(value, bool) or not math.isfinite(result) or result < 0:
        raise CaseError("tolerance must be finite and nonnegative")
    return result


def _interval(value):
    if value is None:
        return
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise CaseError("balance interval must have two bounds")
    try:
        finite = all(not isinstance(x, bool) and isinstance(x, (int, float))
                     and math.isfinite(x) for x in value)
    except OverflowError:
        finite = False
    if not finite or value[0] > value[1]:
        raise CaseError("balance interval must contain finite ordered bounds")


def _case(manifest, input_validator, document, golden):
    expected = manifest["expected"]
    rel = _tolerance(manifest["comparison"]["relative_tolerance"])
    absolute = _tolerance(manifest["comparison"]["absolute_tolerance"])
    if expected["outcome"] == "replay":
        _interval(expected["balance_interval_w"])
    errors = list(input_validator.iter_errors(document))
    if errors:
        if expected == {"outcome": "validation_error", "error_stage": "schema"}:
            return "PASS", "expected schema validation error"
        raise CaseError(f"unexpected schema validation error: {errors[0].message}")
    if expected == {"outcome": "validation_error", "error_stage": "schema"}:
        raise CaseError("expected schema validation error, but input is valid")
    try:
        result = replay_observations.replay(document)
    except (ValueError, TypeError, OverflowError) as exc:
        if expected == {"outcome": "validation_error", "error_stage": "replay"}:
            return "PASS", "expected replay validation error"
        raise CaseError(f"unexpected replay validation error: {exc}") from exc
    if expected["outcome"] == "validation_error":
        raise CaseError("expected replay validation error, but replay succeeded")
    if manifest["output_mode"] == "enhanced":
        if not hasattr(replay_observations, "replay_enhanced"):
            return "SKIP", "enhanced replay unavailable"
        enhanced = replay_observations.replay_enhanced
        if not callable(enhanced):
            raise CaseError("replay_enhanced is not callable")
        try:
            result = enhanced(document)
        except (ValueError, TypeError, OverflowError) as exc:
            raise CaseError(f"enhanced replay failed: {exc}") from exc
    try:
        observations = result["observations"]
        if not isinstance(observations, list) or len(observations) != 1:
            raise CaseError("expected exactly one replay observation")
        power = observations[0]["power"]
        actual_interval = power["balance_interval_w"]
        _interval(actual_interval)
        _compare(power["classification"], expected["classification"], rel, absolute, "$.classification")
        _compare(actual_interval, expected["balance_interval_w"], rel, absolute, "$.balance_interval_w")
        if manifest["output_mode"] == "enhanced":
            codes = power["reason_codes"]
            if (not isinstance(codes, list) or any(not isinstance(code, str) for code in codes)
                    or len(codes) != len(set(codes))
                    or set(codes) != set(expected.get("reason_codes", []))):
                raise CaseError("enhanced reason codes differ from expected exact set")
    except (KeyError, TypeError) as exc:
        raise CaseError(f"invalid replay output: {exc}") from exc
    if golden is not None:
        _compare(result, golden, rel, absolute)
    return "PASS", "replay matched"


def run_suite(suite_file):
    suite_file = Path(suite_file).resolve()
    root = suite_file.parent
    suite = _load(suite_file)
    if not isinstance(suite, list) or not suite:
        raise CaseError("suite must be a non-empty array")
    manifest_validator = _validator(_load(ROOT / "manifest_schema.json"))
    input_validator = _validator(_load(ROOT / "schema_v1.json"))
    cases = []
    seen = set()
    for entry in suite:
        if (not isinstance(entry, dict) or set(entry) - {"manifest", "golden"}
                or "manifest" not in entry):
            raise CaseError("suite entries require manifest and optionally golden")
        manifest = _load(_path(root, entry["manifest"]))
        errors = list(manifest_validator.iter_errors(manifest))
        if errors:
            raise CaseError(f"invalid manifest {entry['manifest']!r}: {errors[0].message}")
        case_id = manifest["case_id"]
        if case_id in seen:
            raise CaseError(f"duplicate case_id: {case_id}")
        seen.add(case_id)
        if _load(_path(root, manifest["input_schema"])) != _load(ROOT / "schema_v1.json"):
            raise CaseError("input_schema must match the bundled schema_v1.json")
        document = _load(_path(root, manifest["input_file"]))
        golden = _load(_path(root, entry["golden"])) if "golden" in entry else None
        if "golden" in entry and not isinstance(golden, dict):
            raise CaseError("golden output must be a JSON object")
        if golden is not None and (manifest["output_mode"] != "legacy"
                                   or manifest["expected"]["outcome"] != "replay"):
            raise CaseError("golden output is supported only for successful legacy cases")
        cases.append((manifest, document, golden))
    results = []
    for manifest, document, golden in cases:
        try:
            status, detail = _case(manifest, input_validator, document, golden)
        except CaseError as exc:
            status, detail = "FAIL", str(exc)
        results.append((manifest["case_id"], status, detail))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", nargs="?", default=str(ROOT / "manifest_suite.json"),
                        help="suite index JSON (default: bundled suite)")
    args = parser.parse_args(argv)
    try:
        results = run_suite(args.suite)
    except (CaseError, jsonschema.SchemaError) as exc:
        print(f"Suite failed: {exc}", file=sys.stderr)
        return 1
    for case_id, status, detail in results:
        print(f"{status} {case_id}: {detail}")
    print(f"{sum(s == 'PASS' for _, s, _ in results)} passed, "
          f"{sum(s == 'FAIL' for _, s, _ in results)} failed, "
          f"{sum(s == 'SKIP' for _, s, _ in results)} skipped")
    return int(any(status == "FAIL" for _, status, _ in results))


if __name__ == "__main__":
    raise SystemExit(main())
