import os
import subprocess
import sys
import unittest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "phone-backup-exporter", "scripts")
sys.path.insert(0, SCRIPTS)


def run(script, *args, env=None):
    p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args], capture_output=True, text=True,
                       encoding="utf-8", env=dict(os.environ, **(env or {})))
    return p.returncode, p.stdout, p.stderr


class WindowsOutput(unittest.TestCase):
    def test_every_script_prints_utf8(self):
        """A Windows pipe is cp1252 by default: one emoji used to crash the report."""
        for name in os.listdir(SCRIPTS):
            if name.endswith(".py"):
                with open(os.path.join(SCRIPTS, name), encoding="utf-8") as f:
                    text = f.read()
                if "\nif __name__ == \"__main__\":" in text:
                    self.assertIn("reconfigure(encoding", text, name)


if __name__ == "__main__":
    unittest.main()
