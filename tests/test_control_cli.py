import subprocess
import sys
import unittest
from pathlib import Path


class ControlCliTests(unittest.TestCase):
    def test_rejects_unsafe_or_ambiguous_cli_before_open(self):
        entrypoint = Path(__file__).resolve().parents[1] / "src" / "main.py"
        cases = [
            (["--port", "COM35", "--remote", "--output", "on"], "requires --confirm-output-on"),
            (["--port", "COM35", "--remote", "--output", "on", "--confirm-output-on",
              "--expect-voltage", "1"], "requires --confirm-output-on"),
            (["--port", "COM35", "--remote", "--set-voltage", "1", "--range", "HIGH"],
             "Choose one action"),
            (["--list", "--set-current", "0.1"], "--list cannot change settings"),
            (["--port", "COM35", "--set-voltage", "1"], "requires --remote"),
            (["--port", "COM35", "--remote", "--expect-voltage", "1"],
             "require --output on"),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                proc = subprocess.run([sys.executable, str(entrypoint), *args],
                                      capture_output=True, text=True, timeout=5)
                self.assertEqual(proc.returncode, 2)
                self.assertIn(message, proc.stderr)
                self.assertNotIn("Connecting to", proc.stdout)


if __name__ == "__main__":
    unittest.main()
