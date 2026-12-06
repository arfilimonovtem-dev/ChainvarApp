# chainvar

Map naturally occurring human missense variants (gnomAD) onto specific chains of
experimental protein structures (PDB). Give it a PDB entry and a chain, and it
tells you which residues of that chain, especially those at a binding interface,
are known to vary in the human population, how often, and how reliable the
mapping is.

## Why this exists

My master's thesis looks at peptide drugs that fail in a subset of patients. One
obvious hypothesis for "non-responders" is that the drug target itself differs
between people: a missense variant in the receptor's binding site could weaken
drug binding or change signalling. The flagship case is the GLP-1 receptor bound
to semaglutide (PDB 7KI0; receptor = chain R, semaglutide = chain P).

Answering "which population variants sit where the drug touches the receptor?"
by hand takes four error-prone steps: read residue positions off the PDB website,
align the PDB sequence against UniProt to catch construct edits, download variants
from gnomAD, and match the positions. Every step involves a different numbering
system. This tool automates the whole chain of steps, makes each step checkable,
and refuses to quietly produce wrong numbers.

### Aims

1. **Correctness** - Every coordinate conversion is explicit and checked.
   Ambiguous situations produce warnings in the output, never silent guesses.
2. **Reproducibility** - Every run writes the inputs, resolved identifiers,
   software versions and warnings next to its results. Raw API responses are cached.
3. **Generality** - Any PDB entry, any protein chain, any human gene in gnomAD.
   GLP-1R is just the first test case.

## What is in the MVP

```
PDB id + chain ──► mmCIF ──► chain SEQRES with label/author numbering + observed flag
                       └──► _struct_ref ──► UniProt accession (unless given)
UniProt entry ──► canonical sequence, gene, Ensembl gene id
align(UniProt, SEQRES) ──► residue map: author residue ↔ UniProt position
gnomAD (GraphQL, one request per gene) ──► missense variants on the MANE Select transcript
residues of interest (your list ∪ contacts with partner chains) ──► join on UniProt position
typed variants (missense, synonymous, predicted LoF) ──► mutation_table.tsv + VMD view
```

Out of scope for the MVP: variant effect prediction (including gain vs loss of
function of a missense change), non-human proteins, AlphaFold models, ClinVar,
and a full graphical interface (see Roadmap).

## The three numbering systems

| System | Example in 7KI0 | Where it comes from | Pitfalls |
|---|---|---|---|
| UniProt position | GLP1R residue 1..463 | UniProt canonical sequence | gnomAD's transcript may encode a different isoform |
| Author numbering (`auth_seq_id`, chain `R`) | what PyMOL and papers show | chosen by the depositors | offsets, gaps, insertion codes (52A) |
| Label numbering (`label_seq_id`, chain `F`) | "F [auth R]" on RCSB | wwPDB, 1..N over SEQRES | rarely what humans mean |

`--chain` and `--residues` use **author** chain ids and numbering, because that is
what you see in papers, PyMOL and the RCSB viewer. The mmCIF table
`_pdbx_poly_seq_scheme` links author and label numbering. Sequence alignment links
the PDB construct to UniProt.

## Installation (Ubuntu 22.04 / 24.04)

```bash
# 1. System packages: Python with venv support, Tk (for the table window), and git
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-tk git

# 2. Get the code and create an isolated environment inside the project
cd ~/projects/chainvar
python3 -m venv .venv
source .venv/bin/activate          # run this in every new terminal

# 3. Install the package in editable mode (".[dev]" adds the ruff linter,
#    ".[app]" the desktop app's PyQt5; combine as ".[dev,app]")
pip install --upgrade pip
pip install -e .

# 4. Check
chainvar --version
```

Why a plain `venv` and not conda: every dependency here is a pure-pip Python
package. Conda earns its weight once you need non-Python binaries (DSSP, MAFFT,
OpenBabel). `uv` (`uv venv && uv pip install -e ".[dev]"`) is a faster drop-in
alternative if you prefer it.

Editable mode (`-e`) means changes to `src/chainvar/*.py` take effect without
reinstalling.

**VMD** (optional, for the 3D view) is free for academic use but needs a
registration, so it is not installed by pip: download it from
https://www.ks.uiuc.edu/Research/vmd/, unpack it, run `./configure`, then `cd src && make install`
(VMD 2.0 installs a plain `sh` start script when `csh` is missing; older 1.9.x versions need
`sudo apt install tcsh`). chainvar finds VMD as `vmd` on your PATH, so add its `bin` folder there,
e.g. for an install under `~/opt/vmd`:

```bash
echo 'export PATH="$HOME/opt/vmd/bin:$PATH"' >> ~/.bashrc   # then open a new terminal
```

Or point chainvar to it directly: `export CHAINVAR_VMD=/path/to/vmd`. Without VMD everything else
works; the run tells you the command to open the view later. Tested with VMD 2.0.0.

## Usage

```bash
# Receptor chain R of 7KI0; interface = residues within 4.5 Å of semaglutide (chain P)
chainvar run --pdb 7KI0 --chain R --partners P --contact you@uni.edu

# Your own residue list (author numbering), only QC-passing variants
chainvar run --pdb 7KI0 --chain R --residues "30-40,63,149-152" --pass-only

# Interface with the G protein instead, at a stricter cutoff
chainvar run --pdb 7KI0 --chain R --partners A,B,G --cutoff 4.0

# Also count non-polymer ligands filed under chain P (semaglutide's linker WF1)
chainvar run --pdb 7KI0 --chain R --partners P --partner-ligands

# Name only the drug ("E [auth P]" on RCSB): every protein chain it touches is
# found and analysed, and each variant row says which chain it is on (R, label F)
chainvar run --pdb 7KI0 --partners E --pass-only

# Many jobs from a table (format below)
chainvar batch jobs.tsv
```

Without `--residues` or `--partners`, the whole chain is selected. When both are
given, the selection is their union.

When a `run` finishes, two windows open: the easy-to-read **mutation table**
(also saved as `mutation_table.tsv`) and **VMD** with the structure, the analysed
chain in blue, residues carrying a missense or LoF variant in red and the other
chains in silver. Both are separate programs: the command returns immediately
and the windows stay open. `--no-show` skips them (files are written either
way); `batch` never opens windows, and nothing opens without a graphical display.
To reopen them later:

```bash
chainvar show results/7KI0_R
```

(or by hand: `python -m chainvar.view results/7KI0_R/mutation_table.tsv` and
`cd results/7KI0_R && vmd -e view_in_vmd.vmd`).

A partner is the **polymer** of that author chain (standard and modified residues,
e.g. Aib8 of semaglutide). Waters filed under the partner's chain id never count.
Non-polymer ligands filed under it count only with `--partner-ligands`. In 7KI0
that adds P137, which touches semaglutide's linker WF1; the water next to E364
never counts. The UniProt accession is read from the
mmCIF unless `--uniprot` is passed (required for chimeric constructs).

`--partners` accepts author or label chain ids (author first, as for `--chain`):
`P` and `E` both mean semaglutide in 7KI0. A partner must be a different chain
from `--chain`: in 7KI0, `--chain F --partners R` names the receptor twice (label F
is author R) and is refused, because every residue touches itself and the whole
chain would count as interface. The error lists every chain with both ids. Without `--chain`, `--partners` runs
the **partner-centric mode**: every polymer chain within the cutoff of the partner
is found; chains with a UniProt reference are analysed (each in its usual
`results/<PDB>_<chain>/` folder); chains without one (nanobodies, antibodies,
peptides) are listed as skipped, with the reason.

The first gnomAD request for a gene takes a few seconds, and gnomAD calls are
deliberately spaced 6.5 s apart (their limit is 10 requests/min per IP). Later
runs read from the cache (`~/.cache/chainvar`). Use `--refresh` to re-download.

### Batch file format

Tab-separated values with a header row. `pdb_id` and `chain` are required. `chain`
may hold several chains separated by commas. `uniprot`, `residues` and `partners`
are optional. A failed job is recorded in `results/batch_report.tsv` and the
batch continues. Example (columns separated by tabs):

```
pdb_id	chain	uniprot	residues	partners
7KI0	R	P43220		P
7KI0	R			A,B
```

The first row is the semaglutide interface with the accession given explicitly,
the second the interface with the G protein α and β subunits.

## Desktop app

`chainvar app` opens one window with four panes: the structure in **VMD**
(top left), **VMD's own controls** (top right), the **mutation table**
(bottom right) and a **terminal** (bottom left). Colours: yellow, white and
light grey.

```bash
pip install -e ".[app]"      # once: adds PyQt5 (its wheels bundle Qt)
chainvar app --install       # once, in the project folder: menu entry + desktop icon
chainvar app                 # or start it from the applications menu / desktop icon
```

In the terminal pane, run chainvar as usual:

```bash
chainvar run --pdb 7KI0 --chain R --partners P --pass-only
chainvar show results/7KI0_R           # reopen earlier results
```

When a run finishes, its table and structure appear in the window's panes
(not in separate windows). Click a table row to highlight that residue in
VMD in yellow; double-click to zoom in on it. Filter the table by type with
the box above it; File > Open results folder shows any earlier result.

**Help > User guide** (F1) opens the user guide and manual, written for
users rather than developers: getting started, every pane, menu, command
and file, and troubleshooting. It is a plain text file,
`src/chainvar/app/user_guide.txt`, so it can also be read in any editor or
with `less`.

**The terminal works out of the box.** It starts bash in the project folder
and activates the Python environment the app itself runs in, whatever kind
it is: a conda env (`conda activate <name>`, loading conda's shell hook if
your `~/.bashrc` does not), a venv (`source .venv/bin/activate`), or a plain
Python (its `bin/` goes first on PATH). Your `~/.bashrc` still runs first, so
prompt and aliases are yours. Nothing to configure: the launcher created by
`--install` runs the very Python you installed chainvar into. Copy and
paste: Ctrl+Shift+C / Ctrl+Shift+V; scroll back with Shift+PageUp or the
mouse wheel.

**VMD** is found as in the CLI (`CHAINVAR_VMD`, then PATH), and also in the
usual install places (`~/opt/vmd*/bin/vmd`, `/usr/local/bin/vmd`, ...),
because a launcher started from the menu does not read `~/.bashrc`.
`--install` remembers where it found VMD; VMD > Choose VMD program sets it
by hand. Keyboard input goes to a VMD pane while the mouse is over it.

| Option | Effect |
|---|---|
| `--workspace DIR` | folder the terminal starts in (default: the saved project folder) |
| `--open DIR` | show this result folder at start |
| `--no-vmd` | start without VMD |
| `--install` / `--uninstall` | add or remove the menu entry, desktop icon and icons (this user only, no sudo) |
| `--no-desktop-shortcut` | with `--install`: menu entry only |

Files: settings in `~/.config/chainvar/app.json`, logs (app and VMD) in
`~/.local/state/chainvar/`, the launcher in
`~/.local/share/applications/chainvar.desktop`.

How it works, briefly: VMD runs as its own program and its two windows are
embedded into the app's window (X11). The app sends VMD Tcl commands through
a private named pipe (VMD reads only one line per arrival on stdin, so stdin
is not used for commands; see `app/vmd.py`). `chainvar run` inside the app's
terminal finds the variable `CHAINVAR_APP_INBOX` and hands its results to
the app through that file instead of opening windows. VMD and the shell end
with the app, even if it is killed.

Needs an X11 session to embed VMD (on Wayland, Qt and VMD run through
XWayland; if embedding is not possible VMD opens in its own windows and
everything else works the same). Tested on Linux Mint 22.3 (X11) with PyQt5
5.15 and VMD 2.0.0. The terminal pane is a small built-in terminal emulator
(colours, full-screen programs such as `less`, no mouse reporting).

## Outputs

`results/<PDB>_<chain>/`

| File | Content |
|---|---|
| `residue_map.tsv` | one row per SEQRES residue: author/label numbering, observed?, PDB aa, UniProt position/aa, `map_status`, selection flags, number of gnomAD missense variants and max AF at that position |
| `variants_on_selection.tsv` | **the main result**: one row per (selected residue × missense variant) |
| `gene_missense_variants.tsv` | all missense variants of the gene, flagged `in_construct` / `observed_in_structure` |
| `alignment.txt` | the UniProt vs SEQRES alignment, for your own inspection |
| `summary.json` | inputs, resolved ids (UniProt, gene, transcript), versions, counts, **warnings** |
| `highlight.pml` | `pymol highlight.pml`: region of interest in yellow sticks, variant sites as red spheres |
| `mutation_table.tsv` | **easy-to-read**: one row per protein change on the selection: `chain`, `residue` (author number), `uniprot_pos`, `original`, `mutated`, `type`, `n_gnomad_variants` |
| `variants_on_selection_all_types.tsv` | the detailed rows behind it: like `variants_on_selection.tsv` but for missense, synonymous and LoF variants, with `consequence`, `variant_type` and LOFTEE's `lof`, `lof_filter`, `lof_flags` |
| `view_in_vmd.vmd`, `<PDB>_model1.pdb` | `vmd -e view_in_vmd.vmd`: the first model, analysed chain blue, missense/LoF residues red, other chains silver |
| `viewer.log` | messages of the table window and VMD (only after they were opened) |

The missense tables above (`variants_on_selection.tsv`, `gene_missense_variants.tsv`)
are unchanged and stay the main result.

### Variant types

| `type` in `mutation_table.tsv` | Meaning | `mutated` shows |
|---|---|---|
| `missense` | one amino acid replaced by another | the new residue, e.g. `Thr` |
| `synonymous` | codon changed, protein unchanged | the same residue again |
| `LoF (stop gained)` | premature stop codon | `Ter` |
| `LoF (frameshift)` | reading frame shifted from this residue on | `fs` |
| `LoF (…, low confidence)` | LOFTEE judged the LoF call unreliable (e.g. near the protein's end) | |

Labels come from VEP's consequence on the MANE Select transcript, as reported
by gnomAD, grouped the way gnomAD's browser groups them. **LoF is a prediction**
from the type of change (gnomAD's "pLoF"), not a measured loss of function.
Whether a missense variant gains or loses function cannot be read from gnomAD,
so chainvar does not label GoF. Splice-site LoF variants change no single
residue, so they cannot be placed on the structure; `summary.json` counts them
(`variant_types.gnomad.lof_without_protein_position`). Start/stop-lost and
in-frame indels are outside the three labels and only counted.

Several gnomAD variants can give the same protein change (different codons for
one amino acid, several frameshifts at one residue). `mutation_table.tsv` shows
that change once, with their number in `n_gnomad_variants`; the detailed table
keeps one row per variant. Synonymous-only residues are not red in VMD.

Residue rows carry both chain ids, `auth_chain` and `label_chain` ("F [auth R]").

Partner-centric mode also writes `results/<PDB>_partner_<chains>/`:

| File | Content |
|---|---|
| `variants_on_partner_interface.tsv` | all hits of all contacted chains, same columns as `variants_on_selection.tsv` |
| `contacted_chains.tsv` | each chain touching the partner: ids, molecule, number of contact residues, UniProt, `ok` / `skipped` / `failed`, hits, reason |
| `partner_summary.json` | inputs, how each partner id was resolved, contacted chains, hit counts, **warnings** |
| `mutation_table.tsv`, `variants_on_partner_interface_all_types.tsv`, `view_in_vmd.vmd` | as above, for all contacted chains together (every analysed chain blue) |

`map_status` values:

- `match`: PDB residue equals UniProt.
- `mismatch`: aligned but different. Usually an engineered mutation, sometimes a
  sequence conflict. A gnomAD variant at such a position is still reported, but the
  structure shows a different residue there than the human wild type.
- `not_in_uniprot`: tag, linker or fusion partner (T4L, BRIL...).
- `unanchored_end`: terminal residues the aligner glued onto UniProt without
  identity support. Treated as unmapped (see Design decisions).

**Always read `warnings` in `summary.json`.** They tell you when the chain is
probably not the protein you think, when gnomAD's protein isoform differs from
UniProt's, or when your residue list contains positions absent from the construct.

## Design decisions and built-in sanity checks

- **mmCIF, not FASTA or legacy PDB.** Only mmCIF carries both numbering systems
  and the observed/unobserved flag, and the legacy format cannot hold large entries.
- **Align against SEQRES, not observed residues.** Disordered loops would
  otherwise create artificial gaps and misplace short segments.
- **Global alignment, BLOSUM62, gap −10/−0.5, free end gaps.** These are the
  parameters from the manual workflow. Free end gaps let constructs be
  truncated or tagged without penalty.
- **Anchored ends.** Free end gaps make the aligner pair tag residues with the
  UniProt residues just before the construct start, as mismatches, because that is
  cheaper than opening an internal gap. Terminal pairs are therefore kept only
  from the first run of 3 identical residues inward. It is a real effect in real
  data: in 7KI0 the aligner pairs the FLAG/HRV-3C tag (numbered 6–23 by the
  authors) with UniProt 1–18, and the trimming un-maps those 18 residues.
- **Isoform check.** Every gnomAD variant's reference amino acid must match
  the UniProt sequence at that position. Mismatching variants are dropped. If more
  than 2% mismatch, the run warns that positions are untrustworthy for that
  protein.
- **Identity check.** Below 90% identity over aligned pairs, the run warns that the
  chain or the UniProt entry is probably wrong.
- **One gnomAD request per gene, cached, throttled.** The API is rate-limited
  per IP, and exceeding the limit gets the IP blocked.

## Known limitations

- Allele frequencies sum gnomAD exome and genome AC/AN. That is an approximation of
  gnomAD's joint frequency.
- The main tables hold simple missense changes only. Synonymous, stop-gained
  and frameshift variants are in the typed tables; splice, start/stop-lost and
  in-frame indel variants are counted but not placed on residues.
- No gain/loss-of-function call for missense variants (see Variant types).
- Interface = heavy-atom distance cutoff on the first model, against the partner
  chain's polymer residues (plus its ligands with `--partner-ligands`). No solvent
  accessibility, no interaction typing, no water-mediated contacts. Alternate
  conformations are not treated specially.
- Our own alignment is used rather than SIFTS. A SIFTS cross-check is planned.
- Human proteins only (gnomAD).

## Project structure

```
chainvar/
├── README.md               this file: idea, aims, usage, design
├── pyproject.toml          package metadata, dependencies, tool config
├── .gitignore
├── docs/                   build_notebook.py + execute_notebook.py: regenerate the documentation
│                           notebook; the frozen source diffs it shows
└── src/chainvar/
    ├── __init__.py         package overview, version
    ├── __main__.py         enables `python -m chainvar`
    ├── cli.py              argparse CLI: `run`, `batch`, `show`, `app`
    ├── pipeline.py         orchestration, selections, output writing
    ├── net.py              HTTP: retries, rate limiting, on-disk cache
    ├── uniprot.py          UniProt REST client and parser
    ├── pdb.py              mmCIF parsing, chain resolution, interface contacts
    ├── align.py            UniProt ↔ SEQRES alignment and residue map
    ├── hgvs.py             protein HGVS parsing (p.Ala316Thr, p.Gln26Ter, p.Gly3fs)
    ├── gnomad.py           gnomAD GraphQL client, missense and typed variant tables
    ├── view.py             VMD script export, table window, launching both
    └── app/                the desktop app (`chainvar app`, needs PyQt5)
        ├── main.py         entry point and options (--install, --open, ...)
        ├── window.py       main window: panes, menus, VMD embedding, results
        ├── terminal.py     terminal pane (pseudo-terminal + Qt drawing)
        ├── vt.py           terminal emulation (no Qt; tested on its own)
        ├── shell.py        terminal start-up: environment activation, project folder
        ├── table.py        mutation-table pane
        ├── guide.py        the Help > User guide window (sections, search)
        ├── user_guide.txt  the user guide and manual (plain text)
        ├── vmd.py          starting and driving VMD (named pipe, Tcl helper)
        ├── x11.py          finding and embedding VMD's windows, keyboard focus
        ├── inbox.py        how `chainvar run` in the terminal hands results to the app
        ├── install.py      menu entry, desktop icon, icons (freedesktop.org)
        ├── config.py       settings, logs and temporary files (XDG folders)
        ├── theme.py        colours
        └── icons/chainvar.svg  the icon: Eye of Horus, the eyeball a red warning sign
```

## Development conventions

- The test suite and example inputs are kept locally and are not part of this
  repository (`tests/`, `examples/` and `results/` are in `.gitignore`).
- `ruff check src` and `ruff format src` keep style consistent.
- Library modules only use `logging.getLogger(__name__)`. Logging is configured
  once, in `cli.py`.
- Pure functions (parse, align, join) are kept separate from I/O (fetch, write),
  so each step can be tested on its own.
- One commit per logical change, with messages that say *why*.

### Reproducibility

`summary.json` records versions and resolved identifiers for each run. To freeze
the exact environment for a thesis chapter:

```bash
pip freeze --exclude-editable > requirements.lock
# later / elsewhere:
pip install -r requirements.lock && pip install -e . --no-deps
```

gnomAD and UniProt are updated over time. The cache keeps a given analysis stable
until you pass `--refresh`, and the `run_utc` field shows when data was fetched.

## Roadmap

- **v0.1 (MVP, this):** CLI, single and batch runs, interface detection, TSV/JSON/PyMOL outputs.
- **v0.2 (trust):** cross-check the residue map against SIFTS (PDBe API) and
  `_struct_ref_seq_dif`, and use gnomAD's joint allele frequency.
- **v0.3 (annotation):** add ClinVar significance and AlphaMissense scores per
  variant, residue solvent accessibility, and conservation.
- **Desktop app (done, 2026-12):** `chainvar app`, see Desktop app above.
- **v0.4 (web interface):** a Streamlit app (`pip install -e ".[ui]"`) with
  a py3Dmol viewer that colours variant sites, plus table filtering and download.
- **v0.5 (scale):** Snakemake workflow for many targets, a Docker image, and
  AlphaFold models for regions unresolved in experimental structures.

## Data sources

- gnomAD v4 (Broad Institute), GraphQL API: https://gnomad.broadinstitute.org/api
- UniProtKB REST API: https://rest.uniprot.org
- RCSB PDB mmCIF files: https://files.rcsb.org

Cite the data resources (gnomAD, UniProt, PDB) in any work that uses this tool's output.

## Key references

- Hauser et al. (2018) Pharmacogenomics of GPCR drug targets. *Cell* 172:41–54. doi:10.1016/j.cell.2017.11.033
- (2023) Human GLP1R variants affecting GLP1R cell surface expression are associated with impaired glucose control and increased adiposity. *Nat Metab* 5:1673–1684. doi:10.1038/s42255-023-00889-6
- Velankar et al. (2013) SIFTS. *Nucleic Acids Res* 41:D483. Dana et al. (2019) *Nucleic Acids Res* 47:D482.
- Gudmundsson et al. (2025) Penetrance of clinically relevant variants in 807,162 gnomAD individuals. *Nat Commun* 16:9623.
- Henikoff & Henikoff (1992) BLOSUM. *PNAS* 89:10915.
