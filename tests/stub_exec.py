"""Executable test stubs that are already cleared to launch."""
import subprocess
from pathlib import Path


def write_stub(path, text):
    # macOS checks a freshly written file on its first direct exec (~0.15 s idle, over 1 s under Gate 2's
    # parallel load). Pay that on a no-op, then rewrite in place: the real stub then meets the 0.5-2 s
    # budgets the code under test enforces, and none of its side effects run during the warm-up.
    path = Path(path)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    subprocess.run([str(path)], check=True, timeout=60)
    path.write_text(text, encoding="utf-8")
