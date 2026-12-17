import hashlib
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
        self.requirements = self.root / "requirements-mlx.txt"
        self.requirements.write_text("test-package")
        self.digest = hashlib.sha256(self.requirements.read_bytes()).hexdigest()
        self.stamp = self.root / ".venv/.bootstrap-complete"
        self.stamp.write_text(self.digest)
        self.installs = self.root / "installs"
        (self.root / "run_pip_ipv4.py").write_text("""
from pathlib import Path
import sys, time
root = Path(__file__).parent
assert sys.argv[1:] == ["install", "--requirement", str(root / "requirements-mlx.txt")]
with (root / "installs").open("a") as log:
    print("install", file=log)
if (root / "fail").exists():
    sys.exit(1)
time.sleep(0.2)
""")
        (self.root / "voice_input_worker.py").write_text("""
import os, sys, time
print(os.getpid(), file=sys.stderr, flush=True)
if sys.argv[-1] == 'wait':
    time.sleep(20)
""")

    def bootstrap(self):
        proc = subprocess.Popen([sys.executable, self.root / "prepare_guard.py", "bootstrap", "--backend", "mlx"],
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.__exit__, None, None, None)
        return proc

    def test_missing_empty_and_different_stamps_install_once_each(self):
        for index, old in enumerate([None, "", "0" * 64], 1):
            if old is None:
                self.stamp.unlink()
            else:
                self.stamp.write_text(old)
            self.assertEqual(self.bootstrap().wait(5), 0)
            self.assertEqual(self.stamp.read_text(), self.digest)
            self.assertEqual(self.bootstrap().wait(5), 0)
            self.assertEqual(len(self.installs.read_text().splitlines()), index)

    def test_failed_install_keeps_mismatch_and_retry_refreshes(self):
        self.stamp.write_text("")
        marker = self.root / "fail"
        marker.touch()
        self.assertNotEqual(self.bootstrap().wait(5), 0)
        self.assertEqual(self.stamp.read_text(), "")
        marker.unlink()
        self.assertEqual(self.bootstrap().wait(5), 0)
        self.assertEqual(self.stamp.read_text(), self.digest)

    def test_two_concurrent_bootstraps_install_changed_requirements_only_once(self):
        self.requirements.write_text("changed")
        first, second = self.bootstrap(), self.bootstrap()
        self.assertEqual(first.wait(5), 0)
        self.assertEqual(second.wait(5), 0)
        self.assertEqual(self.installs.read_text().splitlines(), ["install"])
        self.assertEqual(self.stamp.read_text(), hashlib.sha256(b"changed").hexdigest())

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
