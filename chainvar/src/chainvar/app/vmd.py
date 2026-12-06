"""Running VMD for the app: start it, find its windows, send it Tcl commands.

HOW THE APP TALKS TO VMD
VMD can read Tcl commands from its standard input, but it reads only ONE
line each time new input arrives: send three lines at once and the last two
wait until something else is sent (seen with VMD 2.0.0). So stdin is not
used for commands. Instead VMD starts with `-e chainvar_vmd.tcl`, a small
helper that reads commands from a named pipe (FIFO, mode 0600, in the user's
runtime folder) through Tcl's event loop, which handles any number of lines
and multi-line commands. Loading a result is `mol delete all; source
view_in_vmd.vmd`; a click in the table calls the helper's
chainvar_highlight.

VMD's stdin is still a pipe held by the app: VMD quits when it reaches end
of input, so it ends with the app. On Linux it also gets SIGTERM if the app
is killed (PR_SET_PDEATHSIG).

The Qt-free helpers (finding the executable, quoting, the highlight command,
mapping table rows to atom indices) are at the top and tested without VMD.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from chainvar.view import VMD_ENV, _atom_residues, _index_selection, _split_label

# Places VMD's installer puts the `vmd` launcher when it is not on PATH (a
# desktop launcher does not read ~/.bashrc, so PATH lines there do not help).
COMMON_VMD_PATTERNS = [
    "~/opt/vmd*/bin/vmd", "~/vmd*/bin/vmd", "~/.local/bin/vmd", "~/bin/vmd",
    "/opt/vmd*/bin/vmd", "/usr/local/vmd*/bin/vmd", "/usr/local/bin/vmd",
]

MAIN_TITLE = "VMD Main"
DISPLAY_TITLE_RE = re.compile(r"^VMD .*OpenGL Display$")

YELLOW = 4   # VMD colour id used to highlight the residue clicked in the table

HIGHLIGHT_PROC = r"""
proc chainvar_highlight {sel center} {
    global chainvar_hl
    if {[molinfo num] == 0} { return }
    set m [molinfo top]
    if {[info exists chainvar_hl] && [lindex $chainvar_hl 0] == $m} {
        set i [mol repindex $m [lindex $chainvar_hl 1]]
        if {$i >= 0} { mol delrep $i $m }
    }
    unset -nocomplain chainvar_hl
    if {$sel eq ""} { return }
    mol representation VDW 1.0 16.0
    mol color ColorID %(yellow)d
    mol material Opaque
    mol selection $sel
    mol addrep $m
    set chainvar_hl [list $m [mol repname $m [expr {[molinfo $m get numreps] - 1}]]]
    if {$center} {
        # zoom in on the residue, keeping the current orientation
        set s [atomselect $m $sel]
        if {[$s num] > 0} {
            set rot [molinfo $m get rotate_matrix]
            display resetview
            molinfo $m set rotate_matrix [list [lindex $rot 0]]
            molinfo $m set center [list [measure center $s]]
            translate to 0 0 0
            scale by 3.0
        }
        $s delete
    }
}
""" % {"yellow": YELLOW}


# Reads commands from the FIFO. Lines are collected until they form a complete
# Tcl command ([info complete]), then run at global level; errors are printed
# to VMD's console (the app's vmd.log) and do not stop the reader.
COMMAND_READER = r"""
proc chainvar_read {chan} {
    global chainvar_buf
    while {[gets $chan line] >= 0} {
        append chainvar_buf $line "\n"
        if {[info complete $chainvar_buf]} {
            set cmd $chainvar_buf
            set chainvar_buf ""
            if {[catch {uplevel #0 $cmd} msg] && $msg ne ""} { puts "chainvar: error: $msg" }
        }
    }
}
proc chainvar_listen {path} {
    global chainvar_buf chainvar_chan
    set chainvar_buf ""
    # RDWR: the reader keeps the FIFO open for writing too, so it never sees
    # end-of-file when no writer is connected.
    set chainvar_chan [open $path {RDWR NONBLOCK}]
    fconfigure $chainvar_chan -blocking 0 -buffering line -translation lf
    fileevent $chainvar_chan readable [list chainvar_read $chainvar_chan]
    puts "chainvar: listening for commands on $path"
}
"""


def helper_script(fifo: Path) -> str:
    """The Tcl file VMD runs at start (-e): highlight procedure + command reader."""
    return HIGHLIGHT_PROC + COMMAND_READER + f"chainvar_listen {tcl_word(str(fifo))}\n"


def locate_vmd(configured: str | None = None) -> str | None:
    """The VMD executable: app setting, $CHAINVAR_VMD, PATH, then usual install places."""
    candidates = [configured, os.environ.get(VMD_ENV), shutil.which("vmd")]
    for pattern in COMMON_VMD_PATTERNS:
        candidates += sorted(glob.glob(os.path.expanduser(pattern)), reverse=True)
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return str(cand)
    return None


def tcl_word(text: str) -> str:
    """Quote text as one Tcl word (paths with spaces, brackets, dollars)."""
    if text and re.fullmatch(r"[A-Za-z0-9_./+:,@%=-]+", text):
        return text
    if "{" not in text and "}" not in text and "\\" not in text:
        return "{" + text + "}"
    return "".join("\\" + ch if ch in '{}[]$"\\; \t' else ch for ch in text)


def load_scene_command(script: Path) -> str:
    return f"mol delete all\nunset -nocomplain chainvar_hl\nsource {tcl_word(str(script))}\n"


def highlight_command(selection: str, center: bool = False) -> str:
    return f"chainvar_highlight {tcl_word(selection) if selection else '{}'} {int(center)}\n"


_STRUCTURE_RE = re.compile(r"^mol new \[file join \$here (.+?)\] type", re.MULTILINE)


def scene_structure(script: Path) -> Path | None:
    """The structure file a view_in_vmd.vmd script loads (next to the script)."""
    try:
        m = _STRUCTURE_RE.search(Path(script).read_text())
    except OSError:
        return None
    return Path(script).parent / m.group(1) if m else None


def residue_selections(structure: Path) -> dict[tuple[str, str], str]:
    """(chain, author residue label) -> VMD atom-index selection, e.g. ('R', '52A')."""
    atoms: dict[tuple[str, int, str], list[int]] = {}
    for i, key in enumerate(_atom_residues(structure)):
        atoms.setdefault(key, []).append(i)
    return {(ch, f"{num}{ic}"): _index_selection(idx) for (ch, num, ic), idx in atoms.items()}


def selection_for(selections: dict[tuple[str, str], str], chain: str, label: str) -> str:
    sel = selections.get((chain, str(label)))
    if sel is None:
        try:
            num, ic = _split_label(str(label))
        except ValueError:
            return ""
        sel = selections.get((chain, f"{num}{ic}"), "")
    return sel


# Started in place of VMD: asks Linux to send VMD SIGTERM when the app dies
# (even if the app is killed or crashes), then becomes VMD. Without this a
# killed app leaves VMD running with its embedded windows gone.
_PDEATHSIG_TRAMPOLINE = (
    "import ctypes, os, signal, sys\n"
    "try:\n"
    "    ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG\n"
    "except (OSError, AttributeError):\n"
    "    pass\n"
    "if os.getppid() != int(sys.argv[1]):\n"
    "    sys.exit(0)   # the app is already gone\n"
    "os.execvp(sys.argv[2], sys.argv[2:])\n")


class VmdProcess:
    """A VMD controlled through a FIFO (see the module docstring). Qt-free."""

    def __init__(self, executable: str, log: Path, env: dict[str, str] | None = None,
                 cwd: Path | None = None, runtime: Path | None = None,
                 args: list[str] | None = None) -> None:
        """args: extra VMD options, e.g. ["-dispdev", "text"] for no window (tests)."""
        self.executable = executable
        self.log = log
        log.parent.mkdir(parents=True, exist_ok=True)
        runtime = runtime or log.parent
        runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        VmdProcess._count += 1
        tag = f"{os.getpid()}-{VmdProcess._count}"
        self.fifo = runtime / f"vmd-commands-{tag}.fifo"
        self.fifo.unlink(missing_ok=True)
        os.mkfifo(self.fifo, 0o600)
        # O_RDWR: opening never blocks, and the data waits in the pipe until
        # VMD has started and opened its end.
        self._fifo_fd: int | None = os.open(self.fifo, os.O_RDWR | os.O_NONBLOCK)
        self.helper = runtime / f"chainvar_vmd-{tag}.tcl"
        self.helper.write_text(helper_script(self.fifo))

        self._log_fh = open(log, "a")
        self._log_fh.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} $ {executable}\n")
        self._log_fh.flush()
        cmd = [executable, *(args or []), "-e", str(self.helper)]
        if sys.platform.startswith("linux"):
            cmd = [sys.executable, "-I", "-S", "-c", _PDEATHSIG_TRAMPOLINE, str(os.getpid()),
                   *cmd]
        try:
            self.proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=self._log_fh, stderr=self._log_fh,
                cwd=cwd, env=env, start_new_session=True)
        except OSError:
            self._cleanup()
            raise

    _count = 0

    @property
    def pid(self) -> int:
        return self.proc.pid

    def running(self) -> bool:
        return self.proc.poll() is None

    def send(self, tcl: str) -> bool:
        """Queue Tcl for VMD (any number of lines). False if VMD is not running."""
        if not self.running() or self._fifo_fd is None:
            return False
        data = tcl.encode() if tcl.endswith("\n") else (tcl + "\n").encode()
        deadline = time.monotonic() + 2.0
        while data:
            try:
                n = os.write(self._fifo_fd, data)
                data = data[n:]
            except BlockingIOError:          # 64 KiB queued: VMD is busy, wait a little
                if time.monotonic() > deadline or not self.running():
                    return False
                time.sleep(0.01)
            except OSError:
                return False
        return True

    def _cleanup(self) -> None:
        if self._fifo_fd is not None:
            try:
                os.close(self._fifo_fd)
            except OSError:
                pass
            self._fifo_fd = None
        for f in (self.fifo, self.helper):
            try:
                f.unlink()
            except OSError:
                pass

    def stop(self, timeout: float = 3.0) -> None:
        if self.running():
            self.send("quit\n")
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()      # end of input also makes VMD quit
            except OSError:
                pass
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(2)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        self._cleanup()
        self._log_fh.close()
