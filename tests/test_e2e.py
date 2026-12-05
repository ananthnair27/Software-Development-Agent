"""End-to-end: run the real SDLC graph through the CLI in a temporary workspace."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def cli(*args):
    return subprocess.run([sys.executable, "-m", "asdlc", *args], cwd=ROOT, capture_output=True, text=True)


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ids = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        for rid in self.ids:
            shutil.rmtree(ROOT / "runs" / rid, ignore_errors=True)

    def run_id(self, name):
        rid = f"test-{name}-{uuid.uuid4().hex[:6]}"
        self.ids.append(rid)
        return rid

    def test_greenfield_then_secret_leak_is_blocked(self):
        ws = str(self.tmp / "ws")
        rid = self.run_id("gf")
        r = cli("run", "greenfield", "--run-id", rid, "--workspace", ws, "--approvals", "policy/approvals.demo.json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((Path(ws) / "shortener" / "service.py").exists())
        self.assertEqual(cli("verify-audit", rid).returncode, 0)

        rid2 = self.run_id("leak")
        r = cli("run", "brownfield", "--run-id", rid2, "--workspace", ws, "--approvals",
                "policy/approvals.faults.json", "--fault", "secret-leak")
        self.assertEqual(r.returncode, 2)
        state = json.loads((ROOT / "runs" / rid2 / "state.json").read_text())
        self.assertEqual(state["stages"]["implement"]["status"], "failed")
        self.assertIn("policy violation", state["stages"]["implement"]["error"])
        self.assertNotIn("sk_live", (Path(ws) / "shortener" / "codes.py").read_text())   # never written / rolled back


if __name__ == "__main__":
    unittest.main()
