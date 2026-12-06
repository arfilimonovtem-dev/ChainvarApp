"""How `chainvar run` in the app's terminal hands its results to the app.

The app gives its terminal an environment variable CHAINVAR_APP_INBOX naming
a file. When it is set, the CLI does not open its own windows: it appends one
JSON line per finished run to that file, and the app (which watches the file)
loads the table and the VMD scene into its panes.

A plain file, not a socket: nothing to clean up if either side crashes,
trivial to test, and a run that finishes after the app closed just writes a
line nobody reads. Each app window has its own inbox file.

No Qt in here: the CLI imports this module.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

INBOX_ENV = "CHAINVAR_APP_INBOX"


def inbox_path() -> Path | None:
    value = os.environ.get(INBOX_ENV)
    return Path(value) if value else None


def post(table: Path, vmd_script: Path | None, title: str,
         inbox: Path | None = None) -> bool:
    """Append one result to the inbox. Returns False when there is no app."""
    inbox = inbox or inbox_path()
    if inbox is None:
        return False
    entry = {"table": str(Path(table).resolve()),
             "vmd_script": str(Path(vmd_script).resolve()) if vmd_script else None,
             "title": title, "time": time.time()}
    # One write() of one short line with O_APPEND: lines from two runs
    # finishing at the same moment cannot interleave.
    data = (json.dumps(entry) + "\n").encode()
    fd = os.open(inbox, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return True


class InboxReader:
    """Reads the lines added to an inbox file since the last call."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.offset = 0
        self._partial = b""

    def read_new(self) -> list[dict]:
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                data = fh.read()
        except FileNotFoundError:
            return []
        self.offset += len(data)
        data = self._partial + data
        *lines, self._partial = data.split(b"\n")
        out = []
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict) and entry.get("table"):
                out.append(entry)
        return out
