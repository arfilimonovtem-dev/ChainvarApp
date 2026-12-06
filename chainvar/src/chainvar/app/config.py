"""Where the app keeps things (XDG base directories) and its settings file.

    settings  $XDG_CONFIG_HOME/chainvar/app.json   (~/.config/chainvar/app.json)
    logs      $XDG_STATE_HOME/chainvar/            (~/.local/state/chainvar/)
    temporary $XDG_RUNTIME_DIR/chainvar/           (falls back to the logs folder)

No Qt in here; tests point XDG_CONFIG_HOME etc. at a temporary folder.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_RECENT = 10


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value and os.path.isabs(value) else Path.home() / default


def config_dir() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "chainvar"


def state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "chainvar"


def runtime_dir() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    path = Path(base) / "chainvar" if base and os.path.isdir(base) else state_dir() / "run"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


_PID_IN_NAME = re.compile(r"^(?:inbox|bashrc|vmd-commands|chainvar_vmd)-(\d+)")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def clean_stale_runtime(folder: Path | None = None) -> list[Path]:
    """Delete temporary files left by app windows that were killed (their pid is gone)."""
    folder = folder or runtime_dir()
    removed = []
    for f in folder.iterdir():
        m = _PID_IN_NAME.match(f.name)
        if m and not _alive(int(m.group(1))):
            try:
                f.unlink()
                removed.append(f)
            except OSError:
                pass
    return removed


def settings_path() -> Path:
    return config_dir() / "app.json"


@dataclass
class Settings:
    workspace: str | None = None      # the folder the terminal opens in
    vmd: str | None = None            # VMD executable chosen by the user
    terminal_font_size: int = 10
    geometry: str | None = None       # Qt window geometry, base64
    splitters: dict[str, str] = field(default_factory=dict)
    recent: list[str] = field(default_factory=list)   # result folders, newest first

    @classmethod
    def load(cls, path: Path | None = None) -> Settings:
        path = path or settings_path()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        try:
            return cls(**known)
        except TypeError:
            return cls()

    def save(self, path: Path | None = None) -> None:
        path = path or settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2) + "\n")
        tmp.replace(path)

    def add_recent(self, folder: Path) -> None:
        f = str(Path(folder).resolve())
        self.recent = [f, *[r for r in self.recent if r != f]][:MAX_RECENT]


def choose_workspace(cli_value: str | None, settings: Settings, cwd: Path | None = None) -> Path:
    """The terminal's folder: --workspace, else the saved one, else where the app started."""
    for value in (cli_value, settings.workspace):
        if value and Path(value).expanduser().is_dir():
            return Path(value).expanduser().resolve()
    return (cwd or Path.cwd()).resolve()
