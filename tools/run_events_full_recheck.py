"""Recheck every integer maximum in an inclusive range, without prior inputs.

Build with cargo build --release and run from the repository root.
COMPLETE means the whole range was processed. Check the UNKNOWN count
before drawing conclusions about coverage.
"""

import argparse
import gzip
import json
import math
import os
from pathlib import Path
import subprocess
import time


DEFAULT_START = 10_000
DEFAULT_THROUGH = 370_169
DEFAULT_TIMEOUT_SECONDS = 600.0
UINT64_MAX = str((1 << 64) - 1)

OPTIONS = [
    "--threads", "0",
    "--root-strengthen",
    "--probes",
    "--root-seconds", "0",
    "--seconds", "0",
    "--node-limit", "0",
    "--prime-chain-steps", UINT64_MAX,
    "--probe-case-events", UINT64_MAX,
    "--probe-members", "0",
    "--root-probe-width", "8",
    "--probe-events", UINT64_MAX,
]


def save(path, record):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def bucket(directory, maximum):
    lower = maximum // 1_000 * 1_000
    return directory / f"{lower}-{lower + 999}"


def validate_yes(maximum, values):
    if not isinstance(values, list) or not values:
        return False
    if any(type(value) is not int or value <= 0 for value in values):
        return False
    members = set(values)
    if len(members) != len(values) or max(members) != maximum:
        return False
    products = {left * right for left in members for right in members}
    return all(left + right in products for left in members for right in members)


def config_has_no_external_premises(config, maximum):
    return (
        isinstance(config, dict)
        and config.get("maximum") == maximum
        and config.get("complete_prefix_base") is None
        and not any(config.get(name) for name in (
            "universal_members", "prime_clauses", "even_bound", "seed_probe",
        ))
    )


def save_record(output, maximum, report):
    record_dir = bucket(output / "records", maximum)
    record_dir.mkdir(parents=True, exist_ok=True)
    save(record_dir / f"{maximum}.json", report)


def captured_text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def run_one(binary, output, maximum, timeout_seconds):
    work = output / "work" / str(maximum)
    work.mkdir(parents=True, exist_ok=True)
    result_path = work / "result.json"
    proof_path = work / "proof.json"
    for path in (result_path, proof_path):
        if path.exists():
            path.unlink()

    command = [
        str(binary), "solve-events", "--maximum", str(maximum),
        *OPTIONS, "--proof", str(proof_path), "--output", str(result_path),
    ]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as error:
        diagnostics = output / "diagnostics" / f"{maximum}.json"
        diagnostics.parent.mkdir(parents=True, exist_ok=True)
        save(diagnostics, {
            "maximum": maximum,
            "kind": "external_wall_timeout",
            "wall_timeout_seconds": timeout_seconds,
            "stdout": captured_text(error.stdout),
            "stderr": captured_text(error.stderr),
        })
        report = {
            "maximum": maximum,
            "status": "UNKNOWN",
            "reason": f"external wall timeout after {timeout_seconds:g}s",
            "recheck_audit": {
                "evidence": "NO_SOLVER_RESULT",
                "external_solver_premises": [],
                "diagnostics_file": str(diagnostics.relative_to(output)),
            },
        }
        save_record(output, maximum, report)
        # A timeout can interrupt a partially written solver result or proof.
        result_path.unlink(missing_ok=True)
        proof_path.unlink(missing_ok=True)
        work.rmdir()
        return "UNKNOWN", {"reason": report["reason"]}

    if completed.returncode or not result_path.exists():
        diagnostics = output / "diagnostics" / f"{maximum}.json"
        diagnostics.parent.mkdir(parents=True, exist_ok=True)
        save(diagnostics, {
            "maximum": maximum,
            "kind": "solver_process_error",
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        })
        return "ERROR", {"reason": f"solver exited with {completed.returncode}"}

    try:
        report = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return "ERROR", {"reason": f"invalid solver result: {error}"}
    if not isinstance(report, dict):
        return "ERROR", {"reason": "solver result is not an object"}
    if not config_has_no_external_premises(report.get("config"), maximum):
        return "ERROR", {"reason": "result config has wrong maximum or an external premise"}
    if report.get("scope") != "complete_original_problem":
        return "ERROR", {"reason": f"unexpected result scope {report.get('scope')}"}

    status = report.get("status")
    if status == "YES":
        if report.get("evidence") != "RAW_VALIDATED_YES" or not validate_yes(
            maximum, report.get("example")
        ):
            return "ERROR", {"reason": "YES witness failed independent arithmetic validation"}
        report["recheck_audit"] = {
            "evidence": "INDEPENDENTLY_RECHECKED_YES_WITNESS",
            "external_solver_premises": [],
        }
    elif status == "NO":
        if report.get("evidence") != "VERIFIED_NO":
            return "ERROR", {"reason": f"NO is not seed-free: {report.get('evidence')}"}
        if not proof_path.is_file():
            return "ERROR", {"reason": "missing NO certificate"}
        try:
            certificate = json.loads(proof_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            return "ERROR", {"reason": f"invalid NO certificate: {error}"}
        if not isinstance(certificate, dict) or certificate.get("maximum") != maximum:
            return "ERROR", {"reason": "NO certificate identifies a different maximum"}
        replay = subprocess.run(
            [str(binary), "verify-events", "--proof", str(proof_path)],
            capture_output=True, text=True, check=False,
        )
        if replay.returncode or replay.stdout.strip() != "VERIFIED_NO":
            return "ERROR", {
                "reason": f"seed-free replay failed: {replay.stdout.strip()}",
                "replay_stderr": replay.stderr,
            }
        proof_dir = bucket(output / "proofs", maximum)
        proof_dir.mkdir(parents=True, exist_ok=True)
        compressed_path = proof_dir / f"{maximum}.proof.json.gz"
        compressed_path.write_bytes(gzip.compress(proof_path.read_bytes(), compresslevel=6))
        proof_path.unlink()
        report["recheck_audit"] = {
            "evidence": "INDEPENDENTLY_REPLAYED_SEED_FREE_NO",
            "proof_replay": "VERIFIED_NO",
            "proof_file": str(compressed_path.relative_to(output)),
            "external_solver_premises": [],
        }
    elif status == "UNKNOWN":
        report["recheck_audit"] = {
            "evidence": "SOLVER_UNKNOWN",
            "external_solver_premises": [],
        }
        save_record(output, maximum, report)
        result_path.unlink(missing_ok=True)
        work.rmdir()
        return "UNKNOWN", {"reason": report.get("reason") or "solver returned UNKNOWN"}
    else:
        return "ERROR", {"reason": report.get("reason") or f"unexpected status {status}"}

    save_record(output, maximum, report)
    result_path.unlink(missing_ok=True)
    work.rmdir()
    return status, {"evidence": report["recheck_audit"]["evidence"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    executable = "apa-exact-search.exe" if os.name == "nt" else "apa-exact-search"
    parser.add_argument("--binary", type=Path, default=Path("target/release") / executable)
    parser.add_argument("--output", type=Path,
                        default=Path("outputs/recheck-every-n-from-10000"))
    parser.add_argument("--start-at", type=int, default=DEFAULT_START)
    parser.add_argument("--through", type=int, default=DEFAULT_THROUGH)
    parser.add_argument("--candidate-timeout-seconds", type=float,
                        default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args()

    if not 1 <= args.start_at <= args.through <= 1_000_000:
        parser.error("require 1 <= start-at <= through <= 1000000")
    if not math.isfinite(args.candidate_timeout_seconds) or args.candidate_timeout_seconds <= 0:
        parser.error("candidate-timeout-seconds must be finite and positive")
    binary = args.binary.resolve()
    if not binary.is_file():
        parser.error(f"binary does not exist: {binary}")

    args.output.mkdir(parents=True, exist_ok=True)
    state_path = args.output / "state.json"
    config = {
        "solver_binary": str(binary),
        "target_sequence": "every integer maximum, inclusive",
        "start_at": args.start_at,
        "through": args.through,
        "candidate_count": args.through - args.start_at + 1,
        "candidate_timeout_seconds": args.candidate_timeout_seconds,
        "solver_options": OPTIONS,
        "external_solver_premises": [],
        "proof_replay": "require VERIFIED_NO; independently validate YES witnesses",
        "outer_order": "ascending; one maximum at a time",
    }
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("config") != config:
            parser.error("recheck configuration differs from the existing output state")
        if state.get("state") == "COMPLETE":
            print(json.dumps({
                "state": "COMPLETE",
                "last_processed": state["last_processed"],
                "counts": state["counts"],
            }), flush=True)
            return 0
        if state.get("state") not in ("RUNNING", "ATTENTION"):
            parser.error(f"cannot resume recheck in state {state.get('state')}")
        state["state"] = "RUNNING"
        state["attention"] = None
    else:
        state = {
            "state": "RUNNING",
            "config": config,
            "last_processed": args.start_at - 1,
            "current_candidate": None,
            "counts": {"YES": 0, "NO": 0, "UNKNOWN": 0, "ERROR": 0},
            "attention": None,
        }
    save(state_path, state)

    for maximum in range(state["last_processed"] + 1, args.through + 1):
        state["current_candidate"] = maximum
        if (maximum - args.start_at) % 100 == 0 and maximum != args.start_at:
            save(state_path, state)
        status, details = run_one(
            binary, args.output, maximum, args.candidate_timeout_seconds,
        )
        state["counts"][status] += 1
        if status == "ERROR":
            state.update(state="ATTENTION", attention={"maximum": maximum, **details})
            save(state_path, state)
            print(json.dumps(state["attention"]), flush=True)
            return 1
        state["last_processed"] = maximum
        state["current_candidate"] = None
        state["last_result"] = {"maximum": maximum, "status": status, **details}
        if (maximum - args.start_at + 1) % 100 == 0 or maximum == args.through:
            save(state_path, state)
        print(json.dumps(state["last_result"]), flush=True)

    state.update(state="COMPLETE", current_candidate=None, attention=None)
    save(state_path, state)
    print(json.dumps({
        "state": "COMPLETE",
        "last_processed": state["last_processed"],
        "counts": state["counts"],
    }), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
