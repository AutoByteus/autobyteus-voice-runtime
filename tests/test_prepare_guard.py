import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipIf(os.name == "nt", "uses Unix venv layout")
class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        runtime = Path(__file__).resolve().parents[1] / "runtime"
        shutil.copy(runtime / "prepare_guard.py", self.root)
        (self.root / ".venv/bin").mkdir(parents=True)
        (self.root / ".venv/bin/python").symlink_to(sys.executable)
        (self.root / ".venv/.bootstrap-complete").touch()
        (self.root / "voice_input_worker.py").write_text("""
import os, sys, time
print(os.getpid(), file=sys.stderr, flush=True)
if sys.argv[-1] == 'wait':
    time.sleep(20)
""")

    def launch(self, mode):
        proc = subprocess.Popen([sys.executable, self.root / "prepare_guard.py", "prepare",
                                 "--backend", "mlx", "--lock-file", self.root / "prepare.lock", mode],
                                stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.__exit__, None, None, None)
        return proc

    def test_second_waits_then_stdin_eof_reaps_child(self):
        one = self.launch("wait")
        pid = int(one.stderr.readline())
        two = self.launch("done")
        self.assertEqual(two.stderr.readline().strip(), '{"type":"waiting-for-lock"}')
        one.stdin.close()
        self.assertNotEqual(one.wait(4), 0)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(two.wait(4), 0)

    def test_os_releases_lock_on_kill(self):
        one = self.launch("wait")
        pid = int(one.stderr.readline())
        try:
            two = self.launch("done")
            self.assertIn("waiting-for-lock", two.stderr.readline())
            one.kill()
            self.assertEqual(two.wait(4), 0)
        finally:
            os.kill(pid, 15)
