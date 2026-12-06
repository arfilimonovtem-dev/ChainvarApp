"""Looking at a result: a VMD scene and a table window, opened after `chainvar run`.

Two independent pieces:

* write_vmd_view (called by the pipeline for every run) writes the first
  model of the entry as a PDB file plus a VMD script that colours it:
      blue   = the analysed chain(s)
      red    = residues carrying a missense or LoF variant on the selection
      silver = every other chain
  Synonymous variants do not change the protein, so a residue that carries
  only synonymous variants stays blue.
* show_results (called by the CLI, `run` only) opens the easy-to-read
  mutation table in a small Tk window and the VMD script in VMD. Both are
  separate processes, so the command returns at once and the windows stay
  open after it exits. `--no-show` turns this off; batch runs never open
  windows.

WHY ATOM INDICES IN THE VMD SCRIPT
VMD versions differ in how they name chains and residues of an mmCIF file
(author or label ids). The script therefore selects atoms by their index in
the PDB file written next to it, and those indices are read back from that
very file, so they are exactly what VMD will load. Readable residue labels
are listed in the script's comments.

Run `python -m chainvar.view results/7KI0_R/mutation_table.tsv` to reopen a
table window by hand.
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from Bio.PDB import PDBIO, MMCIFIO
from Bio.PDB.MMCIF2Dict import MMCIF2Dict

from chainvar import __version__
from chainvar.pdb import first_model

log = logging.getLogger(__name__)

VMD_SCRIPT = "view_in_vmd.vmd"
VMD_ENV = "CHAINVAR_VMD"      # path to the vmd executable, if it is not on PATH
VIEWER_LOG = "viewer.log"     # stderr of the table window and VMD, next to the results

# VMD's default colour ids
BLUE, RED, SILVER = 0, 1, 6

# Limits of the fixed-column PDB format
_PDB_MAX_ATOMS = 99_999
_PDB_RESSEQ = range(-999, 10_000)

_LABEL_RE = re.compile(r"^(-?\d+)([A-Za-z]?)$")


@dataclass
class VmdView:
    script: Path
    structure: Path
    analysed: str           # VMD selection of the analysed chain(s)
    variants: str           # VMD selection of the red residues ('' if none)
    red_residues: list[tuple[str, str]]   # (auth chain, auth label) drawn red
    not_in_model: list[tuple[str, str]]   # red candidates without coordinates


# ----------------------------------------------------------- VMD export
def _write_structure(model, base: Path) -> Path:
    """Write the model as PDB when the format can hold it, else as mmCIF."""
    atoms = sum(1 for _ in model.get_atoms())
    fits_pdb = (atoms <= _PDB_MAX_ATOMS
                and all(len(ch.id) == 1 for ch in model)
                and all(r.id[1] in _PDB_RESSEQ for r in model.get_residues()))
    if fits_pdb:
        path, io = base.with_suffix(".pdb"), PDBIO()
    else:
        path, io = base.with_suffix(".cif"), MMCIFIO()
    io.set_structure(model)
    io.save(str(path))
    return path


def _atom_residues(path: Path) -> list[tuple[str, int, str]]:
    """(chain, resseq, icode) of every atom, in file order = VMD's index order."""
    if path.suffix == ".pdb":
        out = []
        for line in path.read_text().splitlines():
            if line.startswith(("ATOM  ", "HETATM")):
                out.append((line[21], int(line[22:26]), line[26].strip()))
        return out
    d = MMCIF2Dict(str(path))
    codes = d.get("_atom_site.pdbx_PDB_ins_code", ["?"] * len(d["_atom_site.auth_seq_id"]))
    return [(ch, int(num), "" if ic in ("?", ".") else ic)
            for ch, num, ic in zip(d["_atom_site.auth_asym_id"], d["_atom_site.auth_seq_id"],
                                   codes, strict=True)]


def _index_selection(indices: Iterable[int]) -> str:
    """[0,1,2,3,7,9,10] -> 'index 0 to 3 7 9 to 10' (VMD range syntax)."""
    idx = sorted(set(indices))
    if not idx:
        return ""
    runs, start = [], idx[0]
    for prev, cur in zip(idx, [*idx[1:], None]):
        if cur != prev + 1:
            runs.append(str(start) if start == prev else f"{start} to {prev}")
            start = cur
    return "index " + " ".join(runs)


def _split_label(label: str) -> tuple[int, str]:
    m = _LABEL_RE.match(str(label))
    if not m:
        raise ValueError(f"Bad author residue label {label!r}")
    return int(m.group(1)), m.group(2).upper()


def write_vmd_view(job_dir: Path, pdb_id: str, cif_text: str, chains: list[str],
                   red_residues: Iterable[tuple[str, str]]) -> VmdView:
    """Write <PDB>_model1.pdb (or .cif) and view_in_vmd.vmd into job_dir.

    chains: author ids of the analysed chain(s), drawn blue.
    red_residues: (author chain, author label) pairs drawn red, e.g. ('R', '52A').
    """
    model = first_model(cif_text)
    structure = _write_structure(model, job_dir / f"{pdb_id.upper()}_model1")
    atoms = _atom_residues(structure)

    wanted = sorted(set(red_residues), key=lambda r: (r[0], *_split_label(r[1])))
    keys = {r: (r[0], *_split_label(r[1])) for r in wanted}
    present = set(atoms)
    red = [r for r in wanted if keys[r] in present]
    missing = [r for r in wanted if keys[r] not in present]
    red_keys = {keys[r] for r in red}

    analysed = _index_selection(i for i, a in enumerate(atoms) if a[0] in chains)
    variants = _index_selection(i for i, a in enumerate(atoms) if a in red_keys)
    if not analysed:
        raise ValueError(f"Chain(s) {chains} have no atoms in {structure.name}")

    script = job_dir / VMD_SCRIPT
    script.write_text(_vmd_script(pdb_id, structure.name, chains, analysed, variants,
                                  red, missing))
    return VmdView(script, structure, analysed, variants, red, missing)


def _wrap(items: list[str], prefix: str = "#   ", width: int = 92) -> list[str]:
    lines, cur = [], prefix
    for it in items:
        if len(cur) + len(it) + 1 > width and cur.strip("# "):
            lines.append(cur.rstrip())
            cur = prefix
        cur += it + " "
    if cur.strip("# "):
        lines.append(cur.rstrip())
    return lines


def _vmd_script(pdb_id: str, structure: str, chains: list[str], analysed: str, variants: str,
                red: list[tuple[str, str]], missing: list[tuple[str, str]]) -> str:
    fmt = "pdb" if structure.endswith(".pdb") else "pdbx"
    lines = [
        f"# chainvar {__version__}: VMD view of {pdb_id.upper()}, analysed chain(s) "
        f"{', '.join(chains)}",
        "#   blue   = analysed chain(s)",
        f"#   red    = residues with a missense or LoF variant on the selection ({len(red)}):",
        *_wrap([f"{c}:{lab}" for c, lab in red] or ["(none)"]),
    ]
    if missing:
        lines += ["#   not drawn, no coordinates in the model (unobserved residues):",
                  *_wrap([f"{c}:{lab}" for c, lab in missing])]
    lines += [
        "#   silver = every other chain",
        f"# Open with:  vmd -e {VMD_SCRIPT}",
        f"# Atoms are selected by their index in {structure} (next to this file),",
        "# so the selections do not depend on how a VMD version names chains.",
        "",
        "set here [file dirname [file normalize [info script]]]",
        f"mol new [file join $here {structure}] type {fmt} waitfor all",
        "set m [molinfo top]",
        "mol delrep 0 $m",
        f"set analysed {{{analysed}}}",
        f"set variants {{{variants}}}",
        "",
        "mol representation NewCartoon",
        "mol material Opaque",
        f"mol color ColorID {SILVER}",
        'mol selection "not water and not ($analysed)"',
        "mol addrep $m",
        f"mol color ColorID {BLUE}",
    ]
    if variants:
        lines += [
            'mol selection "($analysed) and not ($variants)"',
            "mol addrep $m",
            f"mol color ColorID {RED}",
            'mol selection "$variants"',
            "mol addrep $m",
            "mol representation Licorice 0.3 12.0 12.0",
            'mol selection "($variants) and not name N C O and not hydrogen"',
            "mol addrep $m",
        ]
    else:
        lines += ['mol selection "$analysed"', "mol addrep $m"]
    lines += ["display resetview", ""]
    return "\n".join(lines)


# ----------------------------------------------------------- launching
def can_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def find_vmd() -> str | None:
    return os.environ.get(VMD_ENV) or shutil.which("vmd")


def _spawn(cmd: list[str], log: Path, cwd: Path | None = None,
           hold_stdin: bool = False) -> subprocess.Popen:
    """Start a window program detached from this terminal.

    A new session lets it survive the CLI exiting and never stop on terminal
    input. Output goes to a log file, NOT to our stdout/stderr: a window
    holding those open would make `chainvar run ... | tee` wait until it closes.

    hold_stdin: VMD reads Tcl commands from stdin and QUITS at end of input
    (seen with VMD 2.0.0, although its help says that needs -eofexit), so
    /dev/null closes it right after the script ran. Instead its stdin is an
    empty pipe whose write end only VMD itself holds (pass_fds): the pipe
    never reaches end of input while VMD runs, and closes when VMD exits, so
    no helper process is left behind.
    """
    with open(log, "a") as fh:
        fh.write(f"$ {' '.join(map(str, cmd))}\n")
        fh.flush()
        if not hold_stdin:
            return subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=fh,
                                    stderr=fh, start_new_session=True)
        read_end, write_end = os.pipe()
        try:
            return subprocess.Popen(cmd, cwd=cwd, stdin=read_end, stdout=fh, stderr=fh,
                                    pass_fds=(write_end,), start_new_session=True)
        finally:
            os.close(read_end)
            os.close(write_end)


def show_results(table: Path, vmd_script: Path | None, title: str) -> list[str]:
    """Open the table window and VMD. Returns messages for the user."""
    msgs = [f"Mutation table: {table}"]
    if vmd_script is not None:
        msgs.append(f"VMD script:     {vmd_script}")
    if not can_display():
        msgs.append("No graphical display (DISPLAY is not set): windows not opened.")
        return msgs
    log = table.parent / VIEWER_LOG
    _spawn([sys.executable, "-m", "chainvar.view", str(table), "--title", title], log)
    if vmd_script is None:
        return msgs
    vmd = find_vmd()
    if vmd is None:
        msgs.append(f"VMD not found: install it (https://www.ks.uiuc.edu/Research/vmd/) or set "
                    f"{VMD_ENV}=/path/to/vmd, then run:  vmd -e {vmd_script}")
        return msgs
    _spawn([vmd, "-e", vmd_script.name], log, cwd=vmd_script.parent, hold_stdin=True)
    msgs.append(f"VMD started ({vmd}); if no window appears, see {log}")
    return msgs


# ----------------------------------------------------------- table window
_TYPE_TAGS = {"missense": "missense", "synonymous": "synonymous"}   # LoF (...) -> 'lof'


def _sort_key(value: str):
    m = _LABEL_RE.match(value)
    return (0, int(m.group(1)), m.group(2)) if m else (1, 0, value)


def table_window(table: Path, title: str | None = None) -> None:
    """Show a mutation_table.tsv in a Tk window (blocks until it is closed)."""
    import tkinter as tk
    from tkinter import ttk

    with open(table, newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = next(reader)
        rows = list(reader)

    type_col = header.index("type") if "type" in header else None
    counts: dict[str, int] = {}
    if type_col is not None:
        for r in rows:
            key = "LoF" if r[type_col].startswith("LoF") else r[type_col]
            counts[key] = counts.get(key, 0) + 1

    root = tk.Tk()
    root.title(title or f"chainvar: {table.parent.name}")
    widths = {col: 8 * max([len(col), *(len(r[i]) for r in rows)]) + 24
              for i, col in enumerate(header)}
    root.geometry(f"{min(sum(widths.values()) + 40, 1400)}x560")

    summary = f"{len(rows)} protein changes"
    if counts:
        summary += ": " + ", ".join(f"{n} {t}" for t, n in sorted(counts.items()))
    ttk.Label(root, text=f"{summary}\nSaved as {table.resolve()}", justify="left",
              padding=(8, 6)).pack(anchor="w")

    frame = ttk.Frame(root)
    frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))
    tree = ttk.Treeview(frame, columns=header, show="headings")
    scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    tree.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")

    def sort_by(col: str, reverse: bool = False) -> None:
        items = [(tree.set(k, col), k) for k in tree.get_children("")]
        items.sort(key=lambda t: _sort_key(t[0]), reverse=reverse)
        for pos, (_, k) in enumerate(items):
            tree.move(k, "", pos)
        tree.heading(col, command=lambda: sort_by(col, not reverse))

    for col in header:
        tree.heading(col, text=col, command=lambda c=col: sort_by(c))
        tree.column(col, width=widths[col], minwidth=40, anchor="w")
    tree.tag_configure("lof", background="#f8d7da")
    tree.tag_configure("synonymous", foreground="#777777")
    for r in rows:
        tag = ""
        if type_col is not None:
            tag = _TYPE_TAGS.get(r[type_col], "lof" if r[type_col].startswith("LoF") else "")
        tree.insert("", "end", values=r, tags=(tag,))
    root.mainloop()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m chainvar.view",
                                description="Show a chainvar mutation_table.tsv in a window.")
    p.add_argument("table", type=Path)
    p.add_argument("--title", default=None)
    args = p.parse_args(argv)
    table_window(args.table, args.title)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
