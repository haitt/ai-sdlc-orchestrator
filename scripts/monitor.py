#!/usr/bin/env python3
"""Zero-LLM monitoring script (1d · 2d · 3d) for AI-Native SDLC.

Runs pure deterministic checks (no model tokens consumed):
- 1d: workspace integrity
- 2d: error/crash log scan
- 3d: real HTTP healthcheck (--health-url) or custom check command (--check-cmd)
Returns exit code 0 when healthy, or exit code 2 with JSON diagnostics when an anomaly is detected.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def run_checks(
    repo_path: str,
    *,
    health_url: str = "",
    check_cmd: str = "",
    latency_threshold_ms: float = 500.0,
    simulate_anomaly: bool = False,
) -> dict:
    repo = Path(repo_path)
    checks = []
    anomaly = False

    # Check 1: Repository exists and is readable
    checks.append({
        "window": "1d",
        "check": "workspace_integrity",
        "status": "ok" if repo.exists() else "fail",
        "detail": f"path={repo} exists={repo.exists()}",
    })
    if not repo.exists():
        anomaly = True

    # Check 2: Look for any error markers or crash logs
    error_logs = list(repo.glob("*.err")) + list(repo.glob("crash*.log")) if repo.exists() else []
    checks.append({
        "window": "2d",
        "check": "error_log_scan",
        "status": "fail" if error_logs else "ok",
        "detail": f"found {len(error_logs)} error log(s)",
    })
    if error_logs:
        anomaly = True

    # Check 3: Real healthcheck URL, custom check command, or simulation flag
    if health_url:
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(health_url, timeout=10.0) as resp:
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
                ok = 200 <= resp.status < 400 and elapsed_ms < latency_threshold_ms
                checks.append({
                    "window": "3d",
                    "check": "http_healthcheck",
                    "status": "ok" if ok else "anomaly",
                    "detail": f"url={health_url} status={resp.status} latency={elapsed_ms}ms (threshold < {latency_threshold_ms}ms)",
                })
                if not ok:
                    anomaly = True
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            anomaly = True
            checks.append({
                "window": "3d",
                "check": "http_healthcheck",
                "status": "anomaly",
                "detail": f"url={health_url} error={exc}",
            })
    elif check_cmd:
        t0 = time.monotonic()
        proc = subprocess.run(check_cmd, shell=True, cwd=str(repo) if repo.exists() else None, capture_output=True, text=True, timeout=30)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        ok = proc.returncode == 0
        checks.append({
            "window": "3d",
            "check": "custom_check_cmd",
            "status": "ok" if ok else "anomaly",
            "detail": f"cmd={check_cmd!r} exit={proc.returncode} duration={elapsed_ms}ms",
            "output": (proc.stdout + proc.stderr)[-500:],
        })
        if not ok:
            anomaly = True
    elif simulate_anomaly:
        anomaly = True
        checks.append({
            "window": "3d",
            "check": "simulated_anomaly",
            "status": "anomaly",
            "detail": "Simulated anomaly requested via --simulate-anomaly",
        })
    else:
        checks.append({
            "window": "3d",
            "check": "post_release_probe",
            "status": "ok",
            "detail": "No external health URL/command configured; workspace checks passed.",
        })

    return {
        "model_involved": False,
        "tokens_used": 0,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "anomaly_detected": anomaly,
        "checks": checks,
        "summary": (
            "Anomaly detected in post-release checks. Escalating to headless diagnose."
            if anomaly
            else "All 1d · 2d · 3d checks healthy. Zero LLM tokens used."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-LLM SDLC monitor script")
    parser.add_argument("--repo", default=os.getcwd())
    parser.add_argument("--health-url", default=os.environ.get("ORCHESTRATOR_HEALTH_URL", ""))
    parser.add_argument("--check-cmd", default=os.environ.get("ORCHESTRATOR_CHECK_CMD", ""))
    parser.add_argument("--latency-threshold-ms", type=float, default=500.0)
    parser.add_argument("--simulate-anomaly", action="store_true")
    args = parser.parse_args()

    report = run_checks(
        args.repo,
        health_url=args.health_url,
        check_cmd=args.check_cmd,
        latency_threshold_ms=args.latency_threshold_ms,
        simulate_anomaly=args.simulate_anomaly,
    )
    print(json.dumps(report, indent=2))
    return 2 if report["anomaly_detected"] else 0


if __name__ == "__main__":
    sys.exit(main())
