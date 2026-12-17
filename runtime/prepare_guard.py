"""Launcher bootstrap and exclusive, parent-bound model preparation."""
import argparse
import errno
import hashlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
STAMP = ENV / ".bootstrap-complete"


def acquire(file, stopped):
    announced = False
    while not stopped.is_set():
        try:
            if os.name == "nt":
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if not announced:
                print('{"type":"waiting-for-lock"}', file=sys.stderr, flush=True)
                announced = True
            stopped.wait(0.1)
    raise InterruptedError("Preparation cancelled.")


def run(command, stopped):
    if stopped.is_set():
        raise InterruptedError("Preparation cancelled.")
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as child:
        while child.poll() is None:
            if not stopped.wait(0.1):
                continue
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], stdout=subprocess.DEVNULL)
            else:
                child.terminate()
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                child.kill()
            raise InterruptedError("Preparation cancelled.")
        if child.returncode:
            # The child's diagnostic is the reason the extension shows.
            raise SystemExit(child.returncode)


def bootstrap(backend, stopped):
    # Starts and Update share this lock. Only guarded prepare also holds the model lock.
    with (ENV.parent / ".venv.lock").open("a+b") as lock:
        acquire(lock, stopped)
        requirements = ROOT / f"requirements-{backend}.txt"
        if not requirements.is_file():
            raise FileNotFoundError(f"Missing requirements file: {requirements}")
        digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
        if not PYTHON.exists():
            STAMP.unlink(missing_ok=True)
            run([sys.executable, "-m", "venv", ENV], stopped)
        elif STAMP.is_file() and STAMP.read_text() == digest:
            return
        run([PYTHON, ROOT / "run_pip_ipv4.py", "install", "--requirement", requirements], stopped)
        STAMP.write_text(digest)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["bootstrap", "prepare"])
    parser.add_argument("--backend", choices=["mlx", "faster-whisper"], required=True)
    parser.add_argument("--lock-file")
    args, model_args = parser.parse_known_args()
    stopped = threading.Event()
    if args.command == "bootstrap":
        bootstrap(args.backend, stopped)
        return
    if not args.lock_file:
        parser.error("guarded prepare requires --lock-file")

    def watch_parent():
        while os.read(0, 1):
            pass
        stopped.set()

    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    threading.Thread(target=watch_parent, daemon=True).start()
    with open(args.lock_file, "a+b") as lock:
        acquire(lock, stopped)
        bootstrap(args.backend, stopped)
        run([PYTHON, ROOT / "voice_input_worker.py", "prepare", "--backend", args.backend, *model_args], stopped)


if __name__ == "__main__":
    try:
        main()
    except OSError as error:
        sys.exit(f"Could not prepare the speech model: {error}")
