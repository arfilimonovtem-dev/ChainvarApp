"""Orchestration: the only module that knows the ORDER of steps.

Data flow for one job (one PDB chain):

   PDB id + chain ──► mmCIF ──► chain SEQRES table (label/auth numbering, observed?)
                         │
                         └──► _struct_ref ──► UniProt accession (unless given)
                                                   │
   UniProt entry (canonical seq, Ensembl gene) ◄───┘
        │
        ├──► align(UniProt, SEQRES) ──► residue_map: auth residue ↔ UniProt position
        │
        └──► gnomAD gene variants ──► missense table (UniProt positions, verified)
                                            │
   residues of interest (user list ∪ interface contacts) ──► JOIN on uniprot_pos
                                            │
                                            ▼
                     results/<PDB>_<chain>/  *.tsv, alignment.txt, summary.json, .pml

The same join is repeated with the typed table (missense + synonymous + LoF):
variants_on_selection_all_types.tsv in full, and mutation_table.tsv, one
easy-to-read row per protein change. The missense-only tables above stay the
main result and are written exactly as before. view.py adds a VMD scene.

Each step lives in its own module and is a (mostly) pure function; this file
just wires them together and writes outputs. That makes every step testable
alone and lets the future UI (Streamlit) call `run_job` directly.
"""

from __future__ import annotations

import json
import logging
import platform
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import Bio
import pandas as pd

from chainvar import __version__
from chainvar.align import align_chain_to_uniprot
from chainvar.gnomad import fetch_gene_variants_raw, missense_table, typed_variant_table
from chainvar.hgvs import three_letter
from chainvar.net import Fetcher
from chainvar.pdb import (
    chain_id_table,
    entity_descriptions,
    fetch_mmcif_text,
    interface_by_chain,
    interface_residues,
    load_chain,
    parse_cif_dict,
    poly_seq_scheme,
    resolve_auth_chains,
    uniprot_accessions_for_entity,
)
from chainvar.uniprot import fetch_uniprot
from chainvar.view import write_vmd_view

log = logging.getLogger(__name__)

# Thresholds are named constants at the top of the module, not magic numbers
# inside if-statements. Anyone reviewing the pipeline can see and question them.
MIN_IDENTITY = 0.90          # below this, the chain probably isn't this UniProt entry
MAX_REF_MISMATCH_FRAC = 0.02  # above this, gnomAD protein != UniProt canonical isoform

# Easy-to-read table. Order of types within a residue: protein-changing first.
MUTATION_TABLE_COLUMNS = ["chain", "residue", "uniprot_pos", "original", "mutated", "type",
                          "n_gnomad_variants"]
_TYPE_ORDER = {"missense": 0, "LoF": 1, "synonymous": 2}
_LOF_KIND = {"stop_gained": "stop gained", "frameshift_variant": "frameshift"}


@dataclass
class Job:
    """All inputs of one run. A dataclass makes the job serialisable (we dump
    it into summary.json) so every result folder records how it was made."""

    pdb_id: str
    chain: str
    uniprot: str | None = None
    residues: str | None = None             # e.g. "140-150,182,52A" (author numbering)
    partners: list[str] = field(default_factory=list)  # chains for interface detection
    cutoff: float = 4.5
    dataset: str = "gnomad_r4"
    pass_only: bool = False
    partner_ligands: bool = False   # also count partner chains' non-polymer ligands (never waters)


# ------------------------------------------------------------- selections
_TOKEN_RE = re.compile(r"^(-?\d+)([A-Za-z]?)$")
_RANGE_RE = re.compile(r"^(-?\d+)-(-?\d+)$")   # allows negative author numbers, e.g. -3-5


def parse_residue_spec(spec: str | None) -> set[str]:
    """'140-150,182,52A' -> {'140', ..., '150', '182', '52A'} (author labels).

    Ranges are integer-only: '52A-55' is ambiguous with insertion codes, so we
    refuse it rather than guess. Validate input at the boundary, fail early.
    """
    labels: set[str] = set()
    if not spec:
        return labels
    for raw in spec.split(","):
        tok = raw.strip()
        if not tok:
            continue
        rng = _RANGE_RE.match(tok)
        if rng:
            lo, hi = int(rng.group(1)), int(rng.group(2))
            if hi < lo:
                raise ValueError(f"Bad range {tok!r}: end before start")
            labels.update(str(i) for i in range(lo, hi + 1))
        else:
            m = _TOKEN_RE.match(tok)
            if not m:
                raise ValueError(f"Bad residue token {tok!r} (use e.g. 182 or 52A)")
            labels.add(m.group(1) + m.group(2).upper())
    return labels


def _ref_matches(variants: pd.DataFrame, seq: str) -> pd.Series:
    # dtype=bool matters: a mask built from an empty list would be float64, and
    # df[float_series] is a COLUMN selection that silently drops every column.
    return pd.Series([(1 <= p <= len(seq)) and seq[p - 1] == r
                      for p, r in zip(variants["uniprot_pos"], variants["ref_aa"], strict=True)],
                     index=variants.index, dtype=bool)


def _type_label(variant_type: str, consequence: str, lof: object) -> str:
    """'missense', 'synonymous', 'LoF (stop gained)', 'LoF (frameshift, low confidence)'."""
    if variant_type != "LoF":
        return variant_type
    detail = _LOF_KIND.get(consequence, consequence)
    if lof == "LC":
        detail += ", low confidence"
    return f"LoF ({detail})"


def mutation_table(hits_all: pd.DataFrame) -> pd.DataFrame:
    """The easy-to-read table: one row per distinct protein change on the selection.

    hits_all is a variants_on_selection_all_types table. Several gnomAD variants
    can give the same protein change (two codons for one amino acid, several
    frameshifts at one residue); they are collapsed into one row and counted in
    n_gnomad_variants. Amino acids are HGVS three-letter codes: 'Ter' is a stop,
    'fs' a frameshift, and a synonymous change repeats the original residue.
    """
    if hits_all.empty:
        return pd.DataFrame(columns=MUTATION_TABLE_COLUMNS)
    t = pd.DataFrame({
        "chain": hits_all["auth_chain"].astype(str),
        "residue": hits_all["auth_label"].astype(str),
        "uniprot_pos": hits_all["uniprot_pos"].astype(int),
        "original": hits_all["ref_aa"].map(three_letter),
        "mutated": hits_all["alt_aa"].map(three_letter),
        "type": [_type_label(v, c, lof) for v, c, lof in
                 zip(hits_all["variant_type"], hits_all["consequence"], hits_all["lof"],
                     strict=True)],
        "_rank": hits_all["variant_type"].map(_TYPE_ORDER),
        "_alt": hits_all["alt_aa"],   # sort like the main table: one-letter code
    })
    keys = ["chain", "residue", "uniprot_pos", "original", "mutated", "type", "_rank", "_alt"]
    t = (t.groupby(keys, sort=False).size().reset_index(name="n_gnomad_variants")
         .sort_values(["chain", "uniprot_pos", "_rank", "_alt", "type"], kind="stable")
         .drop(columns=["_rank", "_alt"]).reset_index(drop=True))
    return t[MUTATION_TABLE_COLUMNS]


def _red_residues(hits_all: pd.DataFrame) -> list[tuple[str, str]]:
    """Residues to draw red: a missense or LoF variant, observed in the model."""
    changing = hits_all[(hits_all["variant_type"] != "synonymous") & hits_all["observed"]]
    return list(dict.fromkeys(zip(changing["auth_chain"].astype(str),
                                  changing["auth_label"].astype(str), strict=True)))


def _hits_by_type(hits_all: pd.DataFrame) -> dict:
    return {t: int((hits_all["variant_type"] == t).sum()) for t in _TYPE_ORDER}


# ------------------------------------------------------------------- core
def run_job(job: Job, fetcher: Fetcher, outdir: Path) -> dict:
    warnings: list[str] = []

    def warn(msg: str) -> None:
        # Warnings go to the log AND into summary.json. A warning that only
        # scrolls past in a terminal is a warning nobody reads.
        log.warning(msg)
        warnings.append(msg)

    # 1. Structure -----------------------------------------------------------
    cif_text = fetch_mmcif_text(job.pdb_id, fetcher)
    cif = parse_cif_dict(cif_text)
    chain = load_chain(cif, job.pdb_id, job.chain)

    # 2. Which UniProt entry? -------------------------------------------------
    accession = job.uniprot
    declared = uniprot_accessions_for_entity(cif, chain.entity_id)
    if accession is None:
        if len(declared) == 1:
            accession = declared[0]
            log.info("UniProt accession from mmCIF _struct_ref: %s", accession)
        elif not declared:
            raise ValueError(f"No UniProt reference in {job.pdb_id} for chain {chain.auth_chain};"
                             " pass --uniprot explicitly.")
        else:
            raise ValueError(f"Chain {chain.auth_chain} maps to several UniProt entries "
                             f"{declared} (chimeric construct?). Pick one with --uniprot.")
    elif declared and accession.upper() not in declared:
        warn(f"--uniprot {accession} differs from the entry's declared reference(s) {declared}.")

    entry = fetch_uniprot(accession, fetcher)

    # 3. Alignment -> residue map -----------------------------------------------
    aln = align_chain_to_uniprot(entry.sequence, chain.residues)
    if aln.identity < MIN_IDENTITY:
        warn(f"Low identity ({aln.identity:.1%}) between chain {chain.auth_chain} and "
             f"{entry.accession}: wrong chain or wrong UniProt entry?")
    rm = aln.residue_map
    rm.insert(0, "pdb_id", chain.pdb_id)
    rm.insert(1, "auth_chain", chain.auth_chain)
    rm.insert(2, "label_chain", chain.label_chain)   # "F [auth R]" on RCSB: both, always
    n_mism = int((rm["map_status"] == "mismatch").sum())
    if n_mism:
        warn(f"{n_mism} construct residue(s) differ from UniProt (engineered mutations or "
             f"conflicts): {', '.join(rm.loc[rm.map_status == 'mismatch', 'auth_label'].head(20))}")

    # 4. gnomAD missense ------------------------------------------------------------
    gene_id = entry.ensembl_gene_ids[0] if len(entry.ensembl_gene_ids) == 1 else None
    if gene_id is None and len(entry.ensembl_gene_ids) > 1:
        warn(f"Several Ensembl genes for {entry.accession}: {entry.ensembl_gene_ids}; "
             f"querying gnomAD by symbol {entry.gene_symbol}.")
    gene = fetch_gene_variants_raw(fetcher, gene_id=gene_id, gene_symbol=entry.gene_symbol,
                                   dataset=job.dataset)
    variants, transcript, vstats = missense_table(gene)

    if variants.empty:
        # Not an error: the table keeps its full schema (gnomad.MISSENSE_COLUMNS),
        # so the run still writes every output, with zero hits.
        warn("gnomAD returned no missense variants on the MANE/canonical transcript.")

    # 4b. THE critical sanity check: does gnomAD's protein == UniProt canonical?
    # For each variant, the reference residue in HGVS must equal UniProt at that
    # position. If many disagree, the transcript encodes a different isoform and
    # every position would be shifted — results would look plausible and be wrong.
    seq = entry.sequence
    variants["ref_matches_uniprot"] = _ref_matches(variants, seq)
    n_bad = int((~variants["ref_matches_uniprot"]).sum())
    frac_bad = n_bad / len(variants) if len(variants) else 0.0
    if frac_bad > MAX_REF_MISMATCH_FRAC:
        warn(f"{n_bad}/{len(variants)} gnomAD reference residues do not match UniProt "
             f"{entry.accession}: transcript {transcript} likely encodes a different isoform. "
             "Positions are NOT trustworthy for this protein.")
    variants = variants[variants["ref_matches_uniprot"]]
    if job.pass_only:
        variants = variants[variants["pass_qc"].astype(bool)]

    # 4c. The same variants plus synonymous and predicted-LoF ones, same checks.
    # The missense rows of this table are the rows of `variants` (same builder).
    typed, _, tstats = typed_variant_table(gene)
    typed["ref_matches_uniprot"] = _ref_matches(typed, seq)
    n_bad_typed = int((~typed["ref_matches_uniprot"]).sum())
    typed = typed[typed["ref_matches_uniprot"]]
    if job.pass_only:
        typed = typed[typed["pass_qc"].astype(bool)]
    has_loftee = any("lof" in v for v in gene.get("variants") or [])
    if not has_loftee and tstats["kept_by_type"]["LoF"]:
        warn("The gnomAD response has no LOFTEE field (recorded before chainvar asked for "
             "it): LoF variants are labelled from their consequence alone, without "
             "LOFTEE's high/low confidence. Rerun with --refresh to fetch it.")

    # 5. Residues of interest -------------------------------------------------------
    user_labels = parse_residue_spec(job.residues)
    rm["in_user_list"] = rm["auth_label"].isin(user_labels)
    unknown = user_labels - set(rm["auth_label"])
    if unknown:
        warn(f"Residues not in chain {chain.auth_chain} SEQRES: {sorted(unknown)[:20]}")

    # Partners may be given as author ('P') or label ('E') ids, like --chain.
    partners = resolve_auth_chains(cif, job.partners) if job.partners else []
    if partners:
        contacts = interface_residues(cif_text, chain.auth_chain, partners, job.cutoff,
                                      include_ligands=job.partner_ligands, cif=cif)
        contact_labels = {f"{n}{i}" for n, i in contacts}
        rm["in_interface"] = rm["auth_label"].isin(contact_labels)
    else:
        rm["in_interface"] = False

    if user_labels or partners:
        rm["selected"] = rm["in_user_list"] | rm["in_interface"]
    else:
        rm["selected"] = True   # no selection given -> whole chain

    # 6. Join ---------------------------------------------------------------------------
    # Per-residue variant counts (useful for colouring structures later).
    per_pos = variants.groupby("uniprot_pos").agg(
        n_missense=("protein_change", "size"), max_af=("af", "max")).reset_index()
    rm = rm.merge(per_pos, on="uniprot_pos", how="left")
    rm["n_missense"] = rm["n_missense"].fillna(0).astype(int)

    keep_cols = ["pdb_id", "auth_chain", "label_chain", "auth_label", "label_seq_id", "observed",
                 "pdb_aa", "uniprot_pos", "uniprot_aa", "map_status",
                 "in_user_list", "in_interface"]
    hits = (rm.loc[rm["selected"] & rm["uniprot_pos"].notna(), keep_cols]
            .merge(variants, on="uniprot_pos", how="inner")
            .sort_values(["uniprot_pos", "alt_aa"]))
    hits_all = (rm.loc[rm["selected"] & rm["uniprot_pos"].notna(), keep_cols]
                .merge(typed, on="uniprot_pos", how="inner")
                .assign(_rank=lambda d: d["variant_type"].map(_TYPE_ORDER))
                .sort_values(["uniprot_pos", "_rank", "alt_aa"], kind="stable")
                .drop(columns="_rank"))
    table = mutation_table(hits_all)

    # Mark positions of the gene-wide table that the construct covers at all.
    covered = set(rm["uniprot_pos"].dropna().astype(int))
    observed = set(rm.loc[rm["observed"], "uniprot_pos"].dropna().astype(int))
    variants = variants.assign(in_construct=variants["uniprot_pos"].isin(covered),
                               observed_in_structure=variants["uniprot_pos"].isin(observed))

    # 7. Write outputs --------------------------------------------------------------------
    job_dir = outdir / f"{chain.pdb_id}_{chain.auth_chain}"
    job_dir.mkdir(parents=True, exist_ok=True)
    # TSV over CSV: protein names and HGVS strings contain commas, rarely tabs.
    rm.to_csv(job_dir / "residue_map.tsv", sep="\t", index=False)
    variants.to_csv(job_dir / "gene_missense_variants.tsv", sep="\t", index=False)
    hits.to_csv(job_dir / "variants_on_selection.tsv", sep="\t", index=False)
    (job_dir / "alignment.txt").write_text(aln.alignment_text)
    _write_pymol(job_dir / "highlight.pml", chain.pdb_id, chain.auth_chain, rm, hits)
    hits_all.to_csv(job_dir / "variants_on_selection_all_types.tsv", sep="\t", index=False)
    table.to_csv(job_dir / "mutation_table.tsv", sep="\t", index=False)
    vmd = write_vmd_view(job_dir, chain.pdb_id, cif_text, [chain.auth_chain],
                         _red_residues(hits_all))
    if vmd.not_in_model:
        warn(f"{len(vmd.not_in_model)} variant residue(s) have no coordinates and are not "
             f"drawn in VMD: {', '.join(lab for _, lab in vmd.not_in_model[:20])}")

    summary = {
        "chainvar_version": __version__,
        "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "biopython": Bio.__version__,
        "pandas": pd.__version__,
        "job": asdict(job),
        "resolved": {
            "auth_chain": chain.auth_chain, "label_chain": chain.label_chain,
            "entity_id": chain.entity_id, "partners": partners, "uniprot": entry.accession,
            "gene_symbol": entry.gene_symbol, "gnomad_gene_id": gene.get("gene_id"),
            "gnomad_transcript": transcript,
        },
        "alignment": {"score": aln.score, "identity": round(aln.identity, 4),
                      "aligned_pairs": aln.aligned_pairs, "mismatches": aln.mismatches,
                      "gaps": aln.gaps},
        "chain": {"seqres_len": len(rm), "observed": int(rm["observed"].sum()),
                  "map_status": rm["map_status"].value_counts().to_dict(),
                  "selected_residues": int(rm["selected"].sum())},
        "gnomad": {**vstats, "ref_mismatch_dropped": n_bad,
                   "after_filters": len(variants),
                   "in_construct": int(variants["in_construct"].sum()),
                   "observed_in_structure": int(variants["observed_in_structure"].sum())},
        "hits": {"variants": len(hits), "residues": int(hits["uniprot_pos"].nunique())},
        "variant_types": {
            "gnomad": {**tstats, "ref_mismatch_dropped": n_bad_typed,
                       "after_filters": _hits_by_type(typed), "loftee_annotation": has_loftee},
            "hits": _hits_by_type(hits_all),
            "hit_residues": int(hits_all["uniprot_pos"].nunique()),
            "protein_changes": len(table),
            "red_in_vmd": len(vmd.red_residues),
        },
        "output_dir": str(job_dir),
        "files": {"mutation_table": "mutation_table.tsv",
                  "variants_all_types": "variants_on_selection_all_types.tsv",
                  "vmd_script": vmd.script.name, "vmd_structure": vmd.structure.name},
        "warnings": warnings,
    }
    # default=str: makes numpy/pandas scalars JSON-serialisable without fuss.
    (job_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    log.info("Done: %d variants at %d selected residues -> %s",
             summary["hits"]["variants"], summary["hits"]["residues"], job_dir)
    return summary


def run_partner_job(pdb_id: str, partners: list[str], fetcher: Fetcher, outdir: Path, *,
                    cutoff: float = 4.5, dataset: str = "gnomad_r4", pass_only: bool = False,
                    partner_ligands: bool = False) -> dict:
    """Partner-centric run: "which variants sit where THIS chain touches the proteins?"

    The user names only the partner (a peptide drug, a ligand chain...), as an
    author or a label id: 'P' or 'E' for semaglutide in 7KI0 ("E [auth P]").
    Every polymer chain that touches it is found (interface_by_chain), and each
    one with a UniProt reference is analysed by run_job with that partner, in
    its usual results/<PDB>_<chain>/ folder. All hits are then combined into
    one table in which every residue carries its chain (author AND label id).

    Contacted chains without a UniProt reference (nanobodies, antibodies,
    other peptides) cannot carry gnomAD variants. They are listed as skipped,
    with the reason, never dropped silently. A target that fails (e.g. a
    chimeric construct needing --uniprot) is recorded and the others still run.

    Writes results/<PDB>_partner_<chains>/: variants_on_partner_interface.tsv,
    contacted_chains.tsv, partner_summary.json.
    """
    warnings: list[str] = []

    def warn(msg: str) -> None:
        log.warning(msg)
        warnings.append(msg)

    cif_text = fetch_mmcif_text(pdb_id, fetcher)
    cif = parse_cif_dict(cif_text)
    given_to_auth = [(given, resolve_auth_chains(cif, [given])[0]) for given in partners]
    partner_auth = list(dict.fromkeys(auth for _, auth in given_to_auth))
    chains = chain_id_table(poly_seq_scheme(cif)).drop_duplicates("auth_chain").set_index("auth_chain")
    molecules = entity_descriptions(cif)

    def describe(auth: str) -> dict:
        if auth not in chains.index:      # a partner that holds only ligands
            return {"auth_chain": auth, "label_chain": None, "entity_id": None, "molecule": None}
        row = chains.loc[auth]
        return {"auth_chain": auth, "label_chain": row["label_chain"],
                "entity_id": row["entity_id"], "molecule": molecules.get(row["entity_id"])}

    contacts = interface_by_chain(cif_text, partner_auth, cutoff, include_ligands=partner_ligands,
                                  cif=cif)
    job_options = {"cutoff": cutoff, "dataset": dataset, "pass_only": pass_only,
                   "partner_ligands": partner_ligands}
    rows, hit_tables, typed_tables = [], [], []
    for auth, residues in contacts.items():
        if not residues:
            continue
        row = {**describe(auth), "contact_residues": len(residues), "uniprot": None,
               "status": None, "hits": 0, "detail": ""}
        if not uniprot_accessions_for_entity(cif, row["entity_id"]):
            row.update(status="skipped", detail="no UniProt reference: not a human gene product "
                                                "(antibody, nanobody, peptide...)")
        else:
            job = Job(pdb_id=pdb_id, chain=auth, partners=partner_auth, **job_options)
            try:
                s = run_job(job, fetcher, outdir)
            except (ValueError, RuntimeError) as exc:
                row.update(status="failed", detail=str(exc))
                warn(f"chain {auth} failed: {exc}")
            else:
                row.update(status="ok", uniprot=s["resolved"]["uniprot"], hits=s["hits"]["variants"])
                warnings.extend(f"chain {auth}: {w}" for w in s["warnings"])
                chain_dir = outdir / f"{pdb_id.upper()}_{auth}"
                read = dict(sep="\t", dtype={"auth_label": str, "label_chain": str})
                hit_tables.append(pd.read_csv(chain_dir / "variants_on_selection.tsv", **read))
                typed_tables.append(pd.read_csv(
                    chain_dir / "variants_on_selection_all_types.tsv", **read))
        rows.append(row)

    contacted = pd.DataFrame(rows, columns=["auth_chain", "label_chain", "entity_id", "molecule",
                                            "contact_residues", "uniprot", "status", "hits",
                                            "detail"])
    if not (contacted["status"] == "ok").any():
        warn(f"No protein chain with a UniProt reference touches {partner_auth} "
             f"within {cutoff} Å: nothing to look up in gnomAD.")
    hits = (pd.concat(hit_tables, ignore_index=True)
            .sort_values(["auth_chain", "uniprot_pos", "alt_aa"], ignore_index=True)
            if hit_tables else pd.DataFrame(columns=["pdb_id", "auth_chain", "label_chain",
                                                     "auth_label", "uniprot_pos", "ref_aa",
                                                     "alt_aa"]))

    hits_all = (pd.concat(typed_tables, ignore_index=True) if typed_tables
                else pd.DataFrame(columns=[*hits.columns, "variant_type", "consequence", "lof"]))
    table = mutation_table(hits_all)

    job_dir = outdir / f"{pdb_id.upper()}_partner_{'_'.join(partner_auth)}"
    job_dir.mkdir(parents=True, exist_ok=True)
    hits.to_csv(job_dir / "variants_on_partner_interface.tsv", sep="\t", index=False)
    hits_all.to_csv(job_dir / "variants_on_partner_interface_all_types.tsv", sep="\t",
                    index=False)
    table.to_csv(job_dir / "mutation_table.tsv", sep="\t", index=False)
    contacted.to_csv(job_dir / "contacted_chains.tsv", sep="\t", index=False)
    analysed = contacted.loc[contacted["status"] == "ok", "auth_chain"].tolist()
    vmd = (write_vmd_view(job_dir, pdb_id, cif_text, analysed, _red_residues(hits_all))
           if analysed else None)
    summary = {
        "chainvar_version": __version__,
        "run_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "python": platform.python_version(), "biopython": Bio.__version__,
        "pandas": pd.__version__,
        "input": {"pdb_id": pdb_id, "partners": partners, **job_options},
        "partners": [{"input": given, **describe(auth)} for given, auth in given_to_auth],
        "contacted_chains": contacted.to_dict(orient="records"),
        "hits": {"variants": len(hits), "residues": int(hits[["auth_chain", "uniprot_pos"]]
                                                       .drop_duplicates().shape[0]),
                 "chains": sorted(hits["auth_chain"].unique().tolist())},
        "variant_types": {"hits": _hits_by_type(hits_all), "protein_changes": len(table),
                          "red_in_vmd": len(vmd.red_residues) if vmd else 0},
        "output_dir": str(job_dir),
        "files": {"mutation_table": "mutation_table.tsv",
                  "variants_all_types": "variants_on_partner_interface_all_types.tsv",
                  "vmd_script": vmd.script.name if vmd else None,
                  "vmd_structure": vmd.structure.name if vmd else None},
        "warnings": warnings,
    }
    (job_dir / "partner_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    log.info("Done: %d variants on %s touching %s -> %s", len(hits),
             ", ".join(summary["hits"]["chains"]) or "no chain", ",".join(partner_auth), job_dir)
    return summary


def _write_pymol(path: Path, pdb_id: str, chain: str, rm: pd.DataFrame, hits: pd.DataFrame) -> None:
    """Tiny PyMOL script: an instant visual check long before we build a UI.

    Open with:  pymol results/7KI0_R/highlight.pml
    """
    def resi(labels) -> str:
        return "+".join(sorted(set(labels), key=lambda s: (int(re.match(r"-?\d+", s)[0]), s)))

    lines = [f"fetch {pdb_id}, async=0", "hide everything", "show cartoon",
             "color grey80", f"color palecyan, chain {chain}"]
    # Only draw the region-of-interest if it is a real subset of the chain;
    # sticks for every residue of a 400-residue receptor is just noise.
    whole_chain = bool(rm["selected"].all())
    sel = rm.loc[rm["selected"] & rm["observed"], "auth_label"]
    if len(sel) and not whole_chain:
        lines += [f"select roi, chain {chain} and resi {resi(sel)}", "show sticks, roi",
                  "color yellow, roi and elem C"]
    if len(hits):
        lines += [f"select variant_sites, chain {chain} and resi {resi(hits['auth_label'])}",
                  "show spheres, variant_sites and name CA", "color red, variant_sites and name CA"]
    lines += [f"orient chain {chain}"]
    path.write_text("\n".join(lines) + "\n")


def run_batch(jobs_tsv: Path, fetcher: Fetcher, outdir: Path, **defaults) -> pd.DataFrame:
    """Run many jobs from a TSV. One failure must not kill the whole batch:
    catch per job, record the error, carry on. Report everything at the end."""
    table = pd.read_csv(jobs_tsv, sep="\t", dtype=str).fillna("")
    required = {"pdb_id", "chain"}
    if not required <= set(table.columns):
        raise ValueError(f"{jobs_tsv} must have columns {sorted(required)} "
                         f"(optional: uniprot, residues, partners)")
    report = []
    for _, r in table.iterrows():
        for ch in [c.strip() for c in r["chain"].split(",") if c.strip()]:
            job = Job(pdb_id=r["pdb_id"].strip(), chain=ch,
                      uniprot=r.get("uniprot") or None, residues=r.get("residues") or None,
                      partners=[p.strip() for p in (r.get("partners") or "").split(",")
                                if p.strip()],
                      **defaults)
            try:
                s = run_job(job, fetcher, outdir)
                report.append({"pdb_id": job.pdb_id, "chain": ch, "status": "ok",
                               "uniprot": s["resolved"]["uniprot"], "hits": s["hits"]["variants"],
                               "warnings": len(s["warnings"]), "error": ""})
            except Exception as exc:  # noqa: BLE001 — deliberate catch-all at the batch boundary
                log.exception("Job %s %s failed", job.pdb_id, ch)
                report.append({"pdb_id": job.pdb_id, "chain": ch, "status": "failed",
                               "uniprot": "", "hits": 0, "warnings": 0, "error": str(exc)})
    rep = pd.DataFrame(report)
    outdir.mkdir(parents=True, exist_ok=True)
    rep.to_csv(outdir / "batch_report.tsv", sep="\t", index=False)
    return rep
