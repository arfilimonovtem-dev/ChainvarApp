"""Entry point of the desktop app: `chainvar app` or `python -m chainvar.app`."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from pathlib import Path

from chainvar import __version__


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="chainvar app",
        description="chainvar desktop app: the structure in VMD, the mutation table and a "
                    "terminal in one window. Needs PyQt5 (pip install 'chainvar[app]'), VMD, "
                    "and an X11 session to embed VMD's windows.")
    p.add_argument("--workspace", metavar="DIR",
                   help="folder the terminal starts in (default: the saved project folder, "
                        "else the current folder)")
    p.add_argument("--open", metavar="DIR", type=Path,
                   help="show this results folder at start, e.g. results/7KI0_R")
    p.add_argument("--no-vmd", action="store_true", help="do not start VMD")
    p.add_argument("--install", action="store_true",
                   help="add chainvar to the applications menu and the desktop (this user "
                        "only), remembering the project folder and VMD")
    p.add_argument("--no-desktop-shortcut", action="store_true",
                   help="with --install: only the menu entry, no desktop icon")
    p.add_argument("--uninstall", action="store_true",
                   help="remove the menu entry, desktop icon and icons again")
    p.add_argument("--version", action="version", version=f"chainvar {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.install or args.uninstall:
        from chainvar.app import install

        if args.uninstall:
            msgs = install.uninstall()
        else:
            ws = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd()
            msgs = install.install(ws, desktop_shortcut=not args.no_desktop_shortcut)
        print("\n".join(msgs))
        return 0

    # Embedding VMD's windows needs Qt on X11 (also inside Wayland, via XWayland).
    original_env = {"QT_QPA_PLATFORM": os.environ.get("QT_QPA_PLATFORM")}
    if os.environ.get("QT_QPA_PLATFORM") not in ("xcb", "offscreen", "minimal"):
        if os.environ.get("DISPLAY"):
            os.environ["QT_QPA_PLATFORM"] = "xcb"
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            or os.environ.get("QT_QPA_PLATFORM") in ("offscreen", "minimal")):
        print("chainvar app: no graphical display (DISPLAY is not set).", file=sys.stderr)
        return 2
    try:
        from chainvar.app.qt import QtCore, QtWidgets
    except ImportError:
        print("chainvar app needs PyQt5. Install it into this environment with\n"
              f"    {sys.executable} -m pip install 'PyQt5>=5.15'\n"
              "(or `pip install -e \".[app]\"` in the chainvar folder).", file=sys.stderr)
        return 2

    from chainvar.app import config, theme
    from chainvar.app.window import MainWindow, app_icon

    state = config.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    config.clean_stale_runtime()
    logging.basicConfig(filename=state / "app.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    # The X11 window class must be "chainvar" for the menu entry's
    # StartupWMClass (taskbar grouping, startup notification).
    app = QtWidgets.QApplication(["chainvar"])
    app.setApplicationName("chainvar")
    app.setApplicationDisplayName("chainvar")
    app.setApplicationVersion(__version__)
    app.setOrganizationName("chainvar")
    app.setDesktopFileName("chainvar")
    app.setWindowIcon(app_icon())
    theme.apply(app)

    settings = config.Settings.load()
    workspace = config.choose_workspace(args.workspace, settings)
    window = MainWindow(workspace, settings, original_env=original_env,
                        start_vmd=not args.no_vmd, open_result=args.open)
    if settings.geometry:
        window.show()
    else:
        window.showMaximized()

    # Ctrl+C in the terminal that started the app, or `kill`: close properly
    # (VMD is told to quit, settings are saved) instead of dying mid-way.
    # Python runs signal handlers only between bytecodes, so a timer gives
    # the interpreter a moment now and then while Qt's loop runs.
    def _close(*_args) -> None:
        window.close()
        app.quit()

    signal.signal(signal.SIGTERM, _close)
    signal.signal(signal.SIGINT, _close)
    tick = QtCore.QTimer(interval=300)
    tick.timeout.connect(lambda: None)
    tick.start()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
