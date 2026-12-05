"""End-to-end demo: three scenarios + human approvals + re-plan + fault injection.

    python demo.py            # everything (about 30 s)
    python demo.py --quick    # only the three scenarios

Works on Windows, macOS and Linux (Python 3.11+, `pip install -r requirements.txt`, no API keys needed).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable


def step(title: str) -> None:
    print("\n" + "#" * 100 + f"\n# {title}\n" + "#" * 100, flush=True)


def asdlc(*args: str, expect: int | None = None) -> int:
    print(f"$ python -m asdlc {' '.join(args)}", flush=True)
    rc = subprocess.run([PY, "-m", "asdlc", *args], cwd=ROOT).returncode
    if expect is not None and rc != expect:
        raise SystemExit(f"unexpected exit code {rc} (expected {expect})")
    return rc


def main() -> None:
    quick = "--quick" in sys.argv
    for d in ("workspace", "workspace_faults", "runs"):
        shutil.rmtree(ROOT / d, ignore_errors=True)

    step("SCENARIO 1 - GREENFIELD: build the URL shortener from an empty workspace "
         "(release pre-approved for the unattended demo)")
    asdlc("run", "greenfield", "--run-id", "greenfield-1", "--approvals", "policy/approvals.demo.json", expect=0)
    shutil.copytree(ROOT / "workspace", ROOT / "workspace_faults",
                    ignore=shutil.ignore_patterns("__pycache__"))

    step("SCENARIO 2 - BROWNFIELD: link expiry + fix duplicate-alias 500. Human approvals are required.")
    asdlc("run", "brownfield", "--run-id", "brownfield-1", expect=2)          # stops: high-risk change
    asdlc("approve", "brownfield-1", "high-risk-change", "--by", "tech-lead", "--note", "additive migration OK")
    asdlc("resume", "brownfield-1", expect=2)                                 # stops: release approval
    asdlc("approve", "brownfield-1", "release", "--by", "release-manager")
    asdlc("resume", "brownfield-1", expect=0)

    step("SCENARIO 3 - AMBIGUOUS: 'Make the short links safer and faster.'")
    asdlc("run", "ambiguous", "--run-id", "ambiguous-1", expect=2)           # stops: confirm assumptions
    asdlc("approve", "ambiguous-1", "requirements-assumptions", "--by", "product-owner", "--note", "use defaults")
    asdlc("resume", "ambiguous-1", expect=2)                                  # stops: config.py is protected
    asdlc("approve", "ambiguous-1", "high-risk-change", "--by", "tech-lead")
    print("\n>>> Expected: the default 'faster = local cache' assumption breaks the expiry contract from scenario 2."
          "\n>>> The integration gate catches it and the workspace is rolled back automatically.", flush=True)
    asdlc("resume", "ambiguous-1", expect=2)
    step("SCENARIO 3 (cont.) - human revises the answers -> dynamic re-plan (unaffected stages are reused)")
    asdlc("revise", "ambiguous-1", "--answers", "scenarios/ambiguous_answers_revised.json", expect=2)
    print("\n>>> The re-plan changed the evidence behind the change review, so the old approval is void.", flush=True)
    asdlc("approve", "ambiguous-1", "high-risk-change", "--by", "tech-lead", "--note", "re-reviewed revised plan")
    asdlc("resume", "ambiguous-1", expect=2)
    asdlc("approve", "ambiguous-1", "release", "--by", "release-manager")
    asdlc("resume", "ambiguous-1", expect=0)

    if not quick:
        ws = str(ROOT / "workspace_faults")
        pre = "policy/approvals.faults.json"
        step("FAULT 1 - flaky test infrastructure -> bounded retry with backoff")
        asdlc("run", "brownfield", "--run-id", "fault-flaky", "--workspace", ws, "--approvals", pre,
              "--fault", "flaky-tests", expect=0)
        shutil.rmtree(ROOT / "workspace_faults")
        shutil.copytree(ROOT / "runs" / "fault-flaky" / "snapshots" / "baseline", ROOT / "workspace_faults")

        step("FAULT 2 - LLM endpoint outage -> retries, then fallback provider")
        asdlc("run", "brownfield", "--run-id", "fault-llm", "--workspace", ws, "--approvals", pre,
              "--fault", "llm-outage", expect=0)
        shutil.rmtree(ROOT / "workspace_faults")
        shutil.copytree(ROOT / "runs" / "fault-llm" / "snapshots" / "baseline", ROOT / "workspace_faults")

        step("FAULT 3 - agent writes a plausible but wrong patch -> tests fail -> rollback -> resume heals")
        asdlc("run", "brownfield", "--run-id", "fault-badpatch", "--workspace", ws, "--approvals", pre,
              "--fault", "bad-patch", expect=2)
        asdlc("resume", "fault-badpatch", expect=0)
        shutil.rmtree(ROOT / "workspace_faults")
        shutil.copytree(ROOT / "runs" / "fault-badpatch" / "snapshots" / "baseline", ROOT / "workspace_faults")

        step("FAULT 4 - agent leaks a credential into code -> policy blocks it BEFORE it is written")
        asdlc("run", "brownfield", "--run-id", "fault-secret", "--workspace", ws, "--approvals", pre,
              "--fault", "secret-leak", expect=2)

    step("AUDIT + METRICS")
    for run in ["greenfield-1", "brownfield-1", "ambiguous-1"]:
        asdlc("verify-audit", run, expect=0)
    asdlc("metrics")
    print("\nDone. Open runs/<run-id>/artifacts/99_engineering_summary.md for each run.")
    print("Start the service:  cd workspace && python -m shortener.server")


if __name__ == "__main__":
    main()
