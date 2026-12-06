"""Command-line interface.

Subcommands:
    chainvar run    --pdb 7KI0 --chain R [--uniprot P43220] [--residues ...] [--partners P]
    chainvar run    --pdb 7KI0 --partners E      (every chain the partner touches)
    chainvar batch  jobs.tsv
    chainvar show   results/7KI0_R               (reopen the table and VMD for a result)
    chainvar app    [--install]                  (the desktop app; needs PyQt5)

Why argparse (stdlib) and not click/typer? Zero extra dependencies, and for
two subcommands it is perfectly readable. Switch when the CLI grows, not before.

After `run`, the easy-to-read mutation table opens in a window and the
structure in VMD (variant residues red, the analysed chain blue). `--no-show`
skips that; `batch` never opens windows. Inside the app's terminal the
results go to the app's table and VMD panes instead (see app/inbox.py).

Exit codes follow Unix convention: 0 = success, non-zero = failure. That lets
shell scripts, Makefiles and workflow managers (Snakemake/Nextflow) detect
failures automatically: `chainvar run ... && echo ok`.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import requests

from chainvar import __version__
from chainvar.app import inbox
from chainvar.net import Fetcher, default_cache_dir
from chainvar.pipeline import Job, run_batch, run_job, run_partner_job
from chainvar.view import show_results


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--dataset", default="gnomad_r4",
                   choices=["gnomad_r4", "gnomad_r3", "gnomad_r2_1"],
                   help="gnomAD dataset (default: gnomad_r4, GRCh38)")
    p.add_argument("--pass-only", action="store_true",
                   help="keep only variants passing gnomAD QC filters")
    p.add_argument("--cutoff", type=float, default=4.5,
                   help="heavy-atom distance cutoff in Å for interface residues (default 4.5)")
    p.add_argument("--partner-ligands", action="store_true",
                   help="also count non-polymer ligands filed under the partner chain(s), "
                        "e.g. semaglutide's linker WF1 in 7KI0 (waters never count)")
    p.add_argument("--out", type=Path, default=Path("results"),
                   help="output directory (default: ./results)")
    p.add_argument("--cache-dir", type=Path, default=None,
                   help=f"download cache (default: {default_cache_dir()})")
    p.add_argument("--refresh", action="store_true",
                   help="ignore cache and re-download everything")
    p.add_argument("--contact", default=None,
                   help="your e-mail, sent in the User-Agent (API etiquette)")
    p.add_argument("-v", "--verbose", action="count", default=0,
                   help="-v for INFO details per request, -vv for DEBUG")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chainvar",
        description="Map gnomAD missense variants onto chains of PDB structures via UniProt.")
    parser.add_argument("--version", action="version", version=f"chainvar {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="one PDB entry, one or more chains")
    run.add_argument("--pdb", required=True, help="PDB id, e.g. 7KI0")
    run.add_argument("--chain", default=None,
                     help="author chain id(s), comma-separated, e.g. R or R,A. Omit it and give "
                          "--partners to analyse every protein chain the partner touches")
    run.add_argument("--uniprot", default=None,
                     help="UniProt accession; inferred from the mmCIF if omitted")
    run.add_argument("--residues", default=None,
                     help="author-numbered residues of interest, e.g. '140-150,182,52A'")
    run.add_argument("--partners", default=None,
                     help="chain(s) whose contacts define interface residues, author or label "
                          "id, e.g. 'P' or 'E' for semaglutide in 7KI0")
    run.add_argument("--no-show", action="store_true",
                     help="do not open the mutation table window and VMD after the run "
                          "(files are written either way)")
    _common(run)

    batch = sub.add_parser("batch", help="many jobs from a TSV file")
    batch.add_argument("jobs", type=Path,
                       help="TSV with columns pdb_id, chain [, uniprot, residues, partners]")
    _common(batch)

    show = sub.add_parser("show", help="reopen the mutation table and VMD for earlier results")
    show.add_argument("folders", type=Path, nargs="+",
                      help="result folder(s) holding mutation_table.tsv, e.g. results/7KI0_R")

    app = sub.add_parser("app", help="the desktop app: VMD, table and terminal in one window",
                         add_help=False)
    app.add_argument("app_args", nargs=argparse.REMAINDER,
                     help="options of the app; see `chainvar app --help`")
    return parser


def _setup_logging(verbosity: int) -> None:
    # Configure logging ONCE, at the entry point. Library modules only call
    # logging.getLogger(__name__). Default WARNING+INFO from our package keeps
    # the terminal readable; -vv shows cache hits and throttling.
    level = logging.DEBUG if verbosity >= 2 else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    if verbosity < 1:
        # third-party chatter (urllib3 connection logs) only when asked for
        logging.getLogger("urllib3").setLevel(logging.WARNING)


def _display(table: Path, vmd: Path | None, title: str, enabled: bool) -> None:
    """Show one result: in the app when running in its terminal, else in windows."""
    if not enabled:
        msgs = [f"Mutation table: {table}"]
    elif inbox.post(table, vmd, title):
        msgs = [f"Mutation table: {table}", "Shown in the chainvar app (table and VMD panes)."]
    else:
        msgs = show_results(table, vmd, title)
    for m in msgs:
        print(m, file=sys.stderr)


def _show(summary: dict, title: str, enabled: bool) -> None:
    """Open the table window and VMD for one finished run (or just name the files)."""
    out = Path(summary["output_dir"])
    files = summary["files"]
    vmd = out / files["vmd_script"] if files.get("vmd_script") else None
    _display(out / files["mutation_table"], vmd, title, enabled)


def _show_folders(folders: list[Path]) -> int:
    """`chainvar show`: reopen results written by an earlier run."""
    from chainvar.view import VMD_SCRIPT

    status = 0
    for folder in folders:
        table = folder / "mutation_table.tsv"
        if not table.is_file():
            print(f"ERROR: {table} not found (is {folder} a chainvar result folder? Results "
                  "written before chainvar 0.1 had no mutation table: re-run the job)",
                  file=sys.stderr)
            status = 2
            continue
        vmd = folder / VMD_SCRIPT
        _display(table, vmd if vmd.is_file() else None, f"chainvar: {folder.resolve().name}",
                 True)
    return status


def main(argv: list[str] | None = None) -> int:
    # argv=None -> argparse reads sys.argv. Accepting argv makes main() callable
    # from tests: main(["run", "--pdb", "7KI0", ...]).
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["app"]:
        # Everything after `app` belongs to the app's own parser (argparse's
        # REMAINDER would trip over a leading --option).
        from chainvar.app.main import main as app_main
        return app_main(argv[1:])
    args = build_parser().parse_args(argv)
    if args.command == "show":
        return _show_folders(args.folders)
    _setup_logging(args.verbose)
    log = logging.getLogger("chainvar")

    fetcher = Fetcher(cache_dir=args.cache_dir, refresh=args.refresh, contact=args.contact)
    common = {"cutoff": args.cutoff, "dataset": args.dataset, "pass_only": args.pass_only,
              "partner_ligands": args.partner_ligands}

    try:
        if args.command == "run":
            partners = [p.strip() for p in (args.partners or "").split(",") if p.strip()]
            if args.chain is None:
                # Partner-centric mode: find the chains the partner touches.
                if not partners:
                    raise ValueError("Give --chain, or --partners alone to analyse every "
                                     "protein chain that the partner touches.")
                if args.residues or args.uniprot:
                    raise ValueError("--residues and --uniprot refer to one chain: "
                                     "they need --chain.")
                summary = run_partner_job(args.pdb, partners, fetcher, args.out, **common)
                for w in summary["warnings"]:
                    print(f"WARNING [{args.pdb} partner {args.partners}]: {w}", file=sys.stderr)
                failed = any(c["status"] == "failed" for c in summary["contacted_chains"])
                _show(summary, f"chainvar: {args.pdb.upper()}, chains touching {args.partners}",
                      not args.no_show)
                return 1 if failed else 0
            for ch in [c.strip() for c in args.chain.split(",") if c.strip()]:
                job = Job(pdb_id=args.pdb, chain=ch, uniprot=args.uniprot,
                          residues=args.residues, partners=partners, **common)
                summary = run_job(job, fetcher, args.out)
                for w in summary["warnings"]:
                    print(f"WARNING [{args.pdb} {ch}]: {w}", file=sys.stderr)
                _show(summary, f"chainvar: {args.pdb.upper()} chain {ch}", not args.no_show)
            return 0

        if args.command == "batch":
            report = run_batch(args.jobs, fetcher, args.out, **common)
            print(report.to_string(index=False))
            return 0 if (report["status"] == "ok").all() else 1

    except (ValueError, RuntimeError) as exc:
        # Expected, user-facing errors: print a clean message, no traceback.
        log.error("%s", exc)
        return 2
    except requests.RequestException as exc:
        # Network/API failure after all retries (offline, 404 for a wrong id, ban).
        log.error("Network error: %s", exc)
        return 3
    except KeyboardInterrupt:
        return 130   # conventional exit code for Ctrl-C
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
