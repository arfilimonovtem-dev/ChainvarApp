"""Menu entry and desktop icon for the app (freedesktop.org standard, any Linux desktop).

`chainvar app --install` writes, for the current user only (no sudo):

    ~/.local/share/applications/chainvar.desktop     the menu entry
    ~/.local/share/icons/hicolor/*/apps/chainvar.*   the icon (SVG + PNG sizes)
    ~/Desktop/chainvar.desktop                       a desktop icon (skip: --no-desktop-shortcut)

The launcher runs THIS Python (sys.executable) with `-m chainvar.app`, so it
uses the environment chainvar is installed in without activating anything.
It also remembers the project folder (the folder you ran --install in, or
--workspace) and where VMD is, because a launcher started from the menu does
not read ~/.bashrc and so may not find a VMD that is only on PATH there.

`chainvar app --uninstall` removes those files again (settings stay).
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from chainvar import __version__
from chainvar.app.config import Settings, settings_path

APP_ID = "chainvar"
MARKER = "X-Chainvar-App=true"     # identifies files we wrote, so uninstall removes only those
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
ICON_SVG = Path(__file__).parent / "icons" / "chainvar.svg"


def data_home() -> Path:
    value = os.environ.get("XDG_DATA_HOME")
    return Path(value) if value and os.path.isabs(value) else Path.home() / ".local" / "share"


def desktop_dir() -> Path | None:
    """The user's desktop folder (localised names included), or None."""
    override = os.environ.get("CHAINVAR_DESKTOP_DIR")
    if override:
        return Path(override)
    try:
        out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True,
                             timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    path = Path(out) if out else Path.home() / "Desktop"
    return path if path.is_dir() and path != Path.home() else None


def _quote_exec(arg: str) -> str:
    """Quote one argument of a desktop entry's Exec key (desktop entry spec)."""
    if arg and not any(c in arg for c in ' \t\n"\'\\><~|&;$*?#()`%'):
        return arg
    escaped = "".join("\\" + c if c in '"`$\\' else c for c in arg)
    return f'"{escaped}"'.replace("%", "%%")


def needs_pythonpath(python: str = sys.executable) -> str | None:
    """The source folder to put on PYTHONPATH if `python` cannot import chainvar by itself."""
    import chainvar

    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    probe = subprocess.run([python, "-c", "import chainvar.app"], cwd="/", env=env,
                           capture_output=True)
    if probe.returncode == 0:
        return None
    return str(Path(chainvar.__file__).resolve().parents[1])


def desktop_entry(python: str, workspace: Path, pythonpath: str | None = None) -> str:
    cmd = [python, "-m", "chainvar.app"]
    if pythonpath:
        cmd = ["env", f"PYTHONPATH={pythonpath}", *cmd]
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        "Name=chainvar",
        "GenericName=Protein variant viewer",
        "Comment=gnomAD variants on PDB chains: mutation table, VMD and a terminal in one window",
        f"Exec={' '.join(_quote_exec(a) for a in cmd)}",
        f"Path={workspace}",
        f"Icon={APP_ID}",
        "Terminal=false",
        "StartupNotify=true",
        f"StartupWMClass={APP_ID}",
        "Categories=Science;Biology;",
        "Keywords=protein;PDB;gnomAD;variant;mutation;VMD;structure;",
        f"X-Chainvar-Version={__version__}",
        MARKER,
        "",
    ])


def _render_pngs(icon_root: Path) -> list[Path]:
    """PNG icons from the SVG, with Qt if possible (some menus ignore SVG icons)."""
    written = []
    try:
        from chainvar.app.qt import API, QtCore, QtGui
        QtSvg = importlib.import_module(f"{API}.QtSvg")
    except ImportError:
        return written
    app = QtGui.QGuiApplication.instance()
    owned = None
    if app is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        owned = QtGui.QGuiApplication(["chainvar-install"])
    try:
        renderer = QtSvg.QSvgRenderer(str(ICON_SVG))
        for size in ICON_SIZES:
            img = QtGui.QImage(size, size, QtGui.QImage.Format.Format_ARGB32)
            img.fill(QtCore.Qt.GlobalColor.transparent)
            painter = QtGui.QPainter(img)
            painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
            renderer.render(painter)
            painter.end()
            out = icon_root / f"{size}x{size}" / "apps" / f"{APP_ID}.png"
            out.parent.mkdir(parents=True, exist_ok=True)
            img.save(str(out), "PNG")
            written.append(out)
    finally:
        del owned
    return written


def _refresh_caches(share: Path) -> None:
    """Tell the desktop about the new files (optional tools; fine if missing)."""
    for cmd in (["update-desktop-database", str(share / "applications")],
                ["gtk-update-icon-cache", "-f", "-t", str(share / "icons" / "hicolor")]):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, capture_output=True, timeout=30)


def install(workspace: Path, desktop_shortcut: bool = True,
            python: str = sys.executable) -> list[str]:
    """Install the launcher. Returns messages for the user."""
    from chainvar.app.vmd import locate_vmd

    share = data_home()
    msgs = []
    entry = desktop_entry(python, workspace, needs_pythonpath(python))

    menu_file = share / "applications" / f"{APP_ID}.desktop"
    menu_file.parent.mkdir(parents=True, exist_ok=True)
    menu_file.write_text(entry)
    msgs.append(f"Menu entry:   {menu_file}")

    icon_root = share / "icons" / "hicolor"
    svg = icon_root / "scalable" / "apps" / f"{APP_ID}.svg"
    svg.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ICON_SVG, svg)
    pngs = _render_pngs(icon_root)
    msgs.append(f"Icon:         {svg}" + (f" (+ {len(pngs)} PNG sizes)" if pngs else ""))

    if desktop_shortcut:
        desk = desktop_dir()
        if desk is None:
            msgs.append("Desktop icon: skipped (no desktop folder found)")
        else:
            shortcut = desk / f"{APP_ID}.desktop"
            shortcut.write_text(entry)
            shortcut.chmod(0o755)
            # Nautilus/Nemo/Caja start a desktop file only once it is trusted
            if shutil.which("gio"):
                subprocess.run(["gio", "set", str(shortcut), "metadata::trusted", "true"],
                               capture_output=True, timeout=10)
            msgs.append(f"Desktop icon: {shortcut}")
    _refresh_caches(share)

    settings = Settings.load()
    settings.workspace = str(workspace)
    vmd = locate_vmd(settings.vmd)
    if vmd and not settings.vmd:
        settings.vmd = vmd
    settings.save()
    msgs.append(f"Project folder: {workspace}  (change it in the app: File > Change project "
                "folder)")
    msgs.append(f"VMD: {vmd}" if vmd else
                "VMD: not found. Install it, or choose it in the app (VMD > Choose VMD program)")
    msgs.append(f"Settings:     {settings_path()}")
    msgs.append("Start chainvar from the applications menu or the desktop icon "
                "(or run `chainvar app`).")
    return msgs


def _ours(path: Path) -> bool:
    try:
        return MARKER in path.read_text()
    except OSError:
        return False


def uninstall() -> list[str]:
    share = data_home()
    removed = []
    candidates = [share / "applications" / f"{APP_ID}.desktop"]
    desk = desktop_dir()
    if desk is not None:
        candidates.append(desk / f"{APP_ID}.desktop")
    for f in candidates:
        if f.is_file() and _ours(f):
            f.unlink()
            removed.append(f)
    icon_root = share / "icons" / "hicolor"
    for f in [icon_root / "scalable" / "apps" / f"{APP_ID}.svg",
              *(icon_root / f"{s}x{s}" / "apps" / f"{APP_ID}.png" for s in ICON_SIZES)]:
        if f.is_file():
            f.unlink()
            removed.append(f)
    _refresh_caches(share)
    msgs = [f"Removed {f}" for f in removed] or ["Nothing to remove: the launcher was not "
                                                 "installed."]
    msgs.append(f"Settings were kept: {settings_path()} (delete it by hand if you like)")
    return msgs
