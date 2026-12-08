#!/usr/bin/env python3
"""Stop only processes from the supplied installation path."""

import os
from pathlib import Path
import select
import signal
import sys


def stop_at(root, program):
    script = os.fsencode(root / program)
    binary = root / Path(program).stem
    pending = []
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                pid = int(entry.name)
                fd = os.pidfd_open(pid)
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            try:
                uid = entry.stat().st_uid
                if uid == 0 or (os.geteuid() != 0 and uid != os.geteuid()):
                    continue
                with (entry / "cmdline").open("rb") as process:
                    arguments = process.read(8192).split(b"\0")
                executable = Path(os.readlink(entry / "exe"))
                python_script = (len(arguments) >= 2 and arguments[1] == script
                                 and executable.name.startswith("python"))
                if not python_script and executable != binary:
                    continue
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                pending.append(fd)
                fd = None
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                pass
            finally:
                if fd is not None:
                    os.close(fd)

        watcher = select.poll()
        for fd in pending:
            watcher.register(fd, select.POLLIN)
        while pending:
            events = watcher.poll(15000)
            if not events:
                raise RuntimeError(f"{program} did not exit. Stop it before uninstalling.")
            for fd, _ in events:
                watcher.unregister(fd)
                pending.remove(fd)
                os.close(fd)
    finally:
        for fd in pending:
            os.close(fd)


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    try:
        for program in ("tray.py", "server.py"):
            stop_at(root, program)
    except (OSError, RuntimeError) as error:
        sys.exit(f"Local Web Mic: {error}")
