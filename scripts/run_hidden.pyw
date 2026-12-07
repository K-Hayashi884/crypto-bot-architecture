"""True zero-window launcher for Windows Scheduled Tasks.

Executed via `.venv\\Scripts\\pythonw.exe` (Windows GUI subsystem -> OS never
allocates a console or Windows Terminal window) and invokes PowerShell with
`CREATE_NO_WINDOW` (0x08000000) + `SW_HIDE` (0), propagating the exact exit code.
"""
from __future__ import annotations

import os
import subprocess
import sys


def main() -> int:
    if len(sys.argv) < 2:
        return 1
    script_path = sys.argv[1]
    extra_args = sys.argv[2:]

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        script_path,
        *extra_args,
    ]

    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
    }
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    proc = subprocess.run(cmd, **kwargs)
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
