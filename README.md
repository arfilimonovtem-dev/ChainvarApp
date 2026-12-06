# chainvar: human genetic variants on protein structures

**chainvar** finds the places where a drug's target protein differs between
people. You give it a protein structure from the
[Protein Data Bank (PDB)](https://www.rcsb.org) and the chain you care about.
It finds every human genetic variant in [gnomAD](https://gnomad.broadinstitute.org)
that changes that protein. It then works out which residue of the structure
each variant hits, and shows the result as a table and in 3D.

![The chainvar desktop app with the GLP-1 receptor / semaglutide structure 7KI0 loaded](docs/screenshots/app_main.png)

*The chainvar desktop app after analysing PDB 7KI0 (GLP-1 receptor bound to
semaglutide). Top left: the structure, with residues that carry variants in red
and the residue selected in the table in yellow. Top right: VMD's own controls.
Bottom left: a terminal. Bottom right: the mutation table.*

---

## Contents

- [Purpose](#why-this-exists)
- [What it does](#what-it-does)
- [Installation](#installation)
- [Using the desktop app](#using-the-desktop-app)
- [Using the command line](#using-the-command-line)
- [The results](#the-results)
- [Limitations](#limitations)
- [Repository layout](#repository-layout)
- [More documentation](#more-documentation)
- [Data sources and citation](#data-sources-and-citation)
- [License](#license)

---

## Purpose

Most drugs work by binding to a protein. Peptide drugs such as semaglutide
don't work equally well in everyone. One explanation is that the target itself
differs between people: a missense variant in the receptor's binding site could
weaken drug binding or change signalling.

To find out which population variants sit where a drug touches its receptor,
you would normally have to do four error-prone steps by hand:

1. read residue numbers off the PDB structure,
2. align the PDB sequence to the reference protein in UniProt (structures often
   contain tags, linkers and engineered mutations),
3. download the variants of the gene from gnomAD,
4. match the positions, even though each source numbers residues differently.

chainvar does all four steps automatically. Each step can be checked, and the
tool warns you instead of quietly giving wrong numbers. The flagship case is the
**GLP-1 receptor bound to semaglutide** (PDB [7KI0](https://www.rcsb.org/structure/7KI0):
receptor = chain R, semaglutide = chain P). chainvar works for any PDB entry,
any protein chain and any human gene in gnomAD.

## What it does

```
PDB id + chain ──► structure (mmCIF) ──► chain sequence, both residue numberings
                                    └──► UniProt accession
UniProt ──► reference protein sequence, gene
align(UniProt, PDB chain) ──► residue map: PDB residue ↔ UniProt position
gnomAD ──► variants of the gene (missense, synonymous, predicted loss-of-function)
residues to look at: the whole chain (default), your own list, and/or the
interface with a partner chain
        ──► join on UniProt position ──► mutation table + 3D view in VMD
```

In short, chainvar:

- **maps variants onto the structure**, translating between PDB author
  numbering, PDB label numbering and UniProt positions;
- **looks wherever you choose**: the whole protein chain (the default), your
  own list of residues (an active site, a domain), or the interface with a
  partner. A partner is optional; see
  [Choosing which residues to analyse](#choosing-which-residues-to-analyse);
- **finds interface residues** when you name a partner: residues within a
  distance cutoff (default 4.5 Å) of another chain, such as a drug, a peptide
  or another protein;
- **sorts variants by type**: *missense* (amino acid changed), *synonymous*
  (protein unchanged) and *LoF* (predicted loss of function: stop gained or
  frameshift);
- **shows the result** as an easy-to-read table and in the 3D viewer
  [VMD](https://www.ks.uiuc.edu/Research/vmd/), and saves everything as plain
  TSV/JSON files;
- **checks itself**: sequence identity between structure and UniProt, isoform
  mismatches with gnomAD, residues missing from the construct. Problems are
  listed as warnings in `summary.json`;
- **records how each result was made**: inputs, resolved identifiers, software
  versions and warnings are saved next to the results. Downloads are cached, so
  a repeated analysis gives the same answer and works offline.

There are two ways to use it: a **desktop app** (one window with the 3D view,
the table and a terminal) and a **command-line tool** (`chainvar`).

## Installation

- **Linux** with a graphical desktop. The app was tested on Linux Mint 22.3
  (Cinnamon, X11); the command-line tool also runs on Ubuntu 22.04 / 24.04.
- **Python 3.10 or newer.**
- **VMD** (optional, for the 3D view). VMD is free for academic use but needs a
  registration, so it is not installed by pip. Without VMD the table, the
  terminal and all result files still work.
- **An internet connection** the first time you analyse a protein. After that,
  chainvar uses its cache in `~/.cache/chainvar`.

### Step 1: get the code

```bash
git clone https://github.com/arfilimonovtem-dev/missense_mutations_obrained.git
cd missense_mutations_obrained/chainvar
```

### Step 2: create a Python environment

Use **either** a plain virtual environment **or** conda.

With `venv` (Ubuntu / Mint):

```bash
sudo apt install -y python3 python3-venv python3-pip python3-tk
python3 -m venv .venv
source .venv/bin/activate          # run this in every new terminal
```

With conda:

```bash
conda create -n chainvar python=3.12
conda activate chainvar
```

### Step 3: install chainvar

Run this inside the `chainvar/` folder, with the environment active:

```bash
pip install --upgrade pip
pip install -e ".[app]"            # chainvar + PyQt5 for the desktop app
```

Use `pip install -e .` if you only want the command-line tool. Check that it
worked:

```bash
chainvar --version
```

### Step 4: install VMD

1. Download VMD from <https://www.ks.uiuc.edu/Research/vmd/> (free registration).
2. Unpack it, run `./configure`, then `cd src && make install`. For example,
   install it under `~/opt/vmd`.
3. Put it on your PATH so chainvar can find it:

```bash
echo 'export PATH="$HOME/opt/vmd/bin:$PATH"' >> ~/.bashrc   # then open a new terminal
```

You can also point chainvar at VMD directly with
`export CHAINVAR_VMD=/path/to/vmd`. The desktop app additionally looks in the
usual install places (`~/opt/vmd*/bin/vmd`, `/usr/local/bin/vmd`) and lets you
pick the program under **VMD > Choose VMD program**. Tested with VMD 2.0.0.

### Step 5 (optional): add the app to your menu and desktop

Go to the folder you want to work in (your *project folder*, where results will
be saved) and run:

```bash
chainvar app --install
```

This adds **chainvar** to the applications menu and puts an icon on your
Desktop, for your user only (no `sudo`). The app remembers the project folder
and the Python environment you installed it from.
`chainvar app --uninstall` removes the menu entry and icons again.

## Using the desktop app

Start it from the applications menu or the Desktop icon, or type:

```bash
chainvar app
```

After a few seconds VMD appears in the two panes at the top.

### 1. Run an analysis in the terminal pane

Click into the **Terminal** pane (bottom left) and type:

```bash
chainvar run --pdb 7KI0 --chain R --partners P --pass-only
```

| Option | Meaning |
|---|---|
| `--pdb 7KI0` | the PDB entry: GLP-1 receptor bound to semaglutide |
| `--chain R` | analyse chain R, the receptor |
| `--partners P` | look only at receptor residues touching chain P, the drug (the *interface*) |
| `--pass-only` | keep only variants that passed gnomAD's quality checks |

`--partners` is optional. Leave it out to analyse the **whole receptor**
instead of only the drug-binding site:

```bash
chainvar run --pdb 7KI0 --chain R --pass-only
```

The terminal is an ordinary bash shell, already in your project folder and with
chainvar's Python environment active. It prints each step as it happens. The
first run can take up to a minute, because chainvar downloads the structure and
the variants (gnomAD is deliberately queried slowly). Later runs read from the
cache and take a few seconds.

![The terminal pane after a chainvar run](docs/screenshots/terminal_run.png)

Here chainvar found 46 interface residues and 44 missense variants at 29 of
them. It also warns that one residue of the structure differs from UniProt
(an engineered mutation at position 260).

### 2. Read the mutation table

When the run finishes, the **mutation table** (bottom right) lists every protein
change found, one per row. The first line sums it up, for example
*74 protein changes: 44 missense, 5 LoF, 25 synonymous*.

| Column | Meaning |
|---|---|
| Chain | the chain the residue is on |
| Residue | the residue number as in the PDB file and in papers |
| UniProt | the position in the reference protein sequence (often, but not always, the same) |
| From / To | the amino acid before and after the change (`Ter` = stop, `fs` = frameshift) |
| Type | `missense`, `synonymous` (grey) or `LoF` (pink) |
| Variants | how many different gnomAD variants give this same protein change |

Use the box at the top right of the table to show one type only. Here it is set
to **LoF**:

![The mutation table filtered to loss-of-function variants](docs/screenshots/table_lof.png)

### 3. Explore the structure

The **Structure** pane shows the analysed chain in **blue**, residues carrying a
missense or LoF variant in **red**, and all other chains in **silver**.

- **Click a row** in the table: that residue lights up as a **yellow** sphere.
- **Double-click a row**: the view also zooms in on it.
- **Drag** with the left mouse button to rotate; **Reset view** fits the whole
  structure again.
- The **VMD controls** pane (top right) is VMD's own main window, with all of
  its menus, representations and plugins.

![The structure pane: receptor in blue, variant residues in red, the selected residue in yellow](docs/screenshots/structure.png)

### 4. Come back to earlier results

Everything is saved in `results/7KI0_R/` inside your project folder. To show it
again later, type `chainvar show results/7KI0_R` in the app's terminal, or use
**File > Open results folder** (Ctrl+O) or **File > Open recent**.

### 5. Get help inside the app

**Help > User guide** (F1) opens the full user guide and manual: getting
started, every pane, menu, command and result file, and troubleshooting. It is
a plain text file, [`chainvar/src/chainvar/app/user_guide.txt`](chainvar/src/chainvar/app/user_guide.txt),
so you can also read it in any editor.

![The built-in user guide](docs/screenshots/user_guide.png)

### App options

| Command | Effect |
|---|---|
| `chainvar app` | start the app |
| `chainvar app --open results/7KI0_R` | start and show this result folder |
| `chainvar app --workspace DIR` | use DIR as the project folder |
| `chainvar app --no-vmd` | start without VMD |
| `chainvar app --install` / `--uninstall` | add / remove the menu entry and Desktop icon |

Useful keys: **Ctrl+Shift+C / Ctrl+Shift+V** copy and paste in the terminal
(Ctrl+C stops a running command, as in any terminal), **F1** user guide,
**F11** full screen. Keyboard input goes to a VMD pane while the mouse is over
it.

## Using the command line

Everything the app does is also available from an ordinary terminal. A
`chainvar run` outside the app opens the mutation table and VMD in their own
windows (`--no-show` skips them; the files are written either way).

### Choosing which residues to analyse

chainvar is not limited to drug or ligand binding sites. You choose where to
look:

| You give | chainvar analyses | Example |
|---|---|---|
| only `--chain` | **the whole chain**: every variant that falls on a residue of the structure | `chainvar run --pdb 7KI0 --chain R` |
| `--residues` | only the residues you list (an active site, a domain, a motif) | `chainvar run --pdb 7KI0 --chain R --residues "30-40,63,149-152"` |
| `--partners` | the *interface*: residues within 4.5 Å of another chain | `chainvar run --pdb 7KI0 --chain R --partners P` |
| `--residues` and `--partners` | both sets together (their union) | |

A partner can be any chain of the structure: a drug, a peptide, another
protein, or a G protein (`--partners A,B,G`). Small non-protein molecules
(ligands) filed under the partner's chain letter count only with
`--partner-ligands`.

Only residues that are present in the structure can be placed on it. Many
structures leave out parts of the protein (truncated ends, flexible loops that
could not be resolved). Variants there are not shown on the structure, but they
are listed in `gene_missense_variants.tsv`, flagged as outside the construct or
not observed.

### More examples

```bash
# Whole receptor chain R of 7KI0 (no --residues and no --partners)
chainvar run --pdb 7KI0 --chain R --pass-only

# Interface with semaglutide (chain P): residues within 4.5 Å of the drug
chainvar run --pdb 7KI0 --chain R --partners P --pass-only

# Your own list of residues (PDB author numbering)
chainvar run --pdb 7KI0 --chain R --residues "30-40,63,149-152" --pass-only

# The interface with the G protein instead, at a stricter cutoff
chainvar run --pdb 7KI0 --chain R --partners A,B,G --cutoff 4.0

# Name only the drug: every protein chain it touches is found and analysed
chainvar run --pdb 7KI0 --partners P --pass-only

# Many jobs from a tab-separated table
chainvar batch jobs.tsv

# Reopen the table and VMD for an earlier result
chainvar show results/7KI0_R
```

Most useful options of `chainvar run`:

| Option | Meaning |
|---|---|
| `--pdb` | PDB id, e.g. `7KI0` (required) |
| `--chain` | chain(s) to analyse, e.g. `R` or `R,A` (author chain ids, as in papers and PyMOL) |
| `--residues` | optional: residues of interest, e.g. `"140-150,182,52A"` |
| `--partners` | optional: chain(s) whose contacts define the interface, e.g. `P` |
| `--cutoff` | interface distance cutoff in Å (default 4.5) |
| `--pass-only` | keep only variants passing gnomAD quality filters |
| `--uniprot` | UniProt accession, if it cannot be read from the structure (e.g. fusion constructs) |
| `--dataset` | `gnomad_r4` (default, GRCh38), `gnomad_r3` or `gnomad_r2_1` |
| `--out` | output folder (default `./results`) |
| `--refresh` | ignore the cache and download everything again |
| `--no-show` | don't open the table and VMD windows |

Run `chainvar run --help` for the full list. A batch file is a TSV with the
columns `pdb_id`, `chain` (required), `uniprot`, `residues`, `partners`
(optional); see [`chainvar/README.md`](chainvar/README.md#batch-file-format).

## The results

Each run writes a folder `results/<PDB>_<chain>/`, for example
`results/7KI0_R/`:

| File | What it contains |
|---|---|
| `mutation_table.tsv` | **the easy-to-read table**: one row per protein change on the selected residues (what the app shows) |
| `variants_on_selection.tsv` | **the main detailed result**: one row per selected residue × missense variant, with allele frequencies |
| `variants_on_selection_all_types.tsv` | the same for missense, synonymous and LoF variants |
| `residue_map.tsv` | every residue of the chain: PDB numbering, UniProt position, mapping status, variant counts |
| `gene_missense_variants.tsv` | all missense variants of the gene, flagged if they fall inside the structure |
| `summary.json` | inputs, resolved ids (UniProt, gene, transcript), versions, counts and **warnings** |
| `alignment.txt` | the UniProt vs structure alignment, for your own inspection |
| `view_in_vmd.vmd` | open the 3D view yourself: `cd results/7KI0_R && vmd -e view_in_vmd.vmd` |
| `highlight.pml` | the same for PyMOL: `pymol highlight.pml` |

**Always read the `warnings` in `summary.json`.** They tell you when the chain is
probably not the protein you think, when gnomAD's protein isoform differs from
UniProt's, or when your residue list contains positions missing from the
structure.

### Variant types

| Type | Meaning |
|---|---|
| `missense` | one amino acid is replaced by another: the protein changes at this spot (the main result) |
| `synonymous` | the DNA changes but the amino acid stays the same |
| `LoF (stop gained)` | a premature stop codon: the protein is cut off here |
| `LoF (frameshift)` | the reading frame shifts from this residue on |
| `LoF (…, low confidence)` | gnomAD's LOFTEE tool doubts the loss-of-function call |

"LoF" is a **prediction** from the type of change (gnomAD's pLoF), not a
measured loss of function. chainvar does **not** say whether a missense change
makes the protein work better or worse, because gnomAD does not contain that
information.

## Limitations

- Human proteins only (gnomAD).
- Interface = heavy-atom distance cutoff on the first model. No solvent
  accessibility, interaction types or water-mediated contacts.
- Allele frequencies add up gnomAD exome and genome counts, which approximates
  gnomAD's joint frequency.
- Splice-site, start/stop-lost and in-frame indel variants are counted but not
  placed on residues.
- No variant effect prediction yet (ClinVar, AlphaMissense and SIFTS
  cross-checks are on the roadmap).
- The desktop app needs Linux. VMD embeds into the window only on X11; on Wayland
  it opens in its own windows and everything else works the same.

## Repository layout

```
missense_mutations_obrained/
├── README.md              this file
├── LICENSE                MIT license
├── docs/screenshots/      the screenshots used in this README
└── chainvar/              the Python package
    ├── README.md          detailed technical documentation
    ├── pyproject.toml     package metadata and dependencies
    ├── docs/              scripts that build the documentation notebook
    └── src/chainvar/
        ├── cli.py         the `chainvar` command: run, batch, show, app
        ├── pipeline.py    orchestration and output files
        ├── pdb.py         structure parsing, chain ids, interface contacts
        ├── align.py       UniProt ↔ structure alignment and residue map
        ├── uniprot.py     UniProt client
        ├── gnomad.py      gnomAD client and variant tables
        ├── hgvs.py        protein change notation (p.Ala316Thr, ...)
        ├── net.py         HTTP retries, rate limiting, cache
        ├── view.py        VMD script and table window
        └── app/           the desktop app (PyQt5) and its user guide
```

## More documentation

- [`chainvar/README.md`](chainvar/README.md): the technical documentation, with
  the three residue numbering systems, design decisions and built-in checks,
  partner-centric mode, every output column and the roadmap.
- [`chainvar/src/chainvar/app/user_guide.txt`](chainvar/src/chainvar/app/user_guide.txt):
  the user guide and manual of the desktop app (also under Help > User guide
  in the app).
- `chainvar --help`, `chainvar run --help`, `chainvar app --help`.

## Data sources and citation

chainvar uses these public resources. Please cite them in any work that uses
its output:

- **gnomAD** v4, Broad Institute: <https://gnomad.broadinstitute.org>
- **UniProtKB**: <https://www.uniprot.org>
- **RCSB Protein Data Bank**: <https://www.rcsb.org>
- **VMD**: Humphrey, W., Dalke, A. and Schulten, K. (1996) VMD: Visual Molecular
  Dynamics. *J. Molec. Graphics* 14:33–38.

gnomAD limits requests per IP address, so chainvar spaces its requests 6.5 s
apart and caches every response. Use `--contact you@example.org` to identify
yourself to the APIs.

## License

chainvar is released under the [MIT License](LICENSE): you may use, copy,
modify and share it, as long as you keep the copyright notice. It comes with no
warranty.

The desktop app uses PyQt5, which is licensed under the GPL v3. chainvar's own
code stays MIT, but if you distribute the app bundled together with PyQt5, that
bundle as a whole must follow the GPL. VMD and the data sources above have their
own terms of use.
