"""gnomAD: population missense variants for a gene.

API FACTS THAT SHAPE THE DESIGN
-------------------------------
* Endpoint: POST https://gnomad.broadinstitute.org/api with a GraphQL query.
* Rate limit: 10 requests per IP per 60 s; abuse gets the IP blocked.
  -> We make ONE request per gene (the gene-level variant list), cache it,
     and the Fetcher throttles gnomAD to one call per 6.5 s.
* GraphQL lets us ask for exactly the fields we need — nothing more. Smaller
  responses, and the query itself documents what we depend on.
* In the gene-level variant list, `hgvsp` / `consequence` / `transcript_id`
  describe the variant's effect on ONE transcript (the canonical/MANE one
  when the variant hits it). We keep only rows whose transcript_id equals
  the gene's MANE Select (fallback: canonical) transcript, so every protein
  position is in one consistent numbering.
* Datasets: gnomad_r4 (v4.x, GRCh38, default), gnomad_r3 (genomes, GRCh38),
  gnomad_r2_1 (GRCh37). The reference genome must match the dataset.

ALLELE FREQUENCY NOTE
---------------------
gnomAD v4 reports exome and genome call sets separately. We sum AC and AN
across both as a simple combined estimate. The browser's "joint" frequency
is computed more carefully (it accounts for samples present in both sets);
switching to the `joint` field is a roadmap item once we verify its shape.

VARIANT TYPES
-------------
missense_table keeps missense variants only (the main result). typed_variant_table
also keeps synonymous and predicted loss-of-function (LoF) variants, labelled
from VEP's consequence as gnomAD's browser groups them, plus LOFTEE's confidence
(`lof`: HC/LC). LoF is a PREDICTION from the variant's consequence, not a
measured effect. Whether a missense variant gains or loses function cannot be
read from gnomAD at all, so chainvar does not label it.
"""

from __future__ import annotations

import logging

import pandas as pd

from chainvar.hgvs import ProteinChange, parse_coding_change, parse_missense
from chainvar.net import Fetcher

log = logging.getLogger(__name__)

GNOMAD_API = "https://gnomad.broadinstitute.org/api"

REFERENCE_FOR_DATASET = {
    "gnomad_r4": "GRCh38",
    "gnomad_r3": "GRCh38",
    "gnomad_r2_1": "GRCh37",
}

# GraphQL query. Variables ($...) are passed separately instead of pasting
# values into the string with f-strings: same reason you never build SQL by
# string concatenation (escaping bugs, injection, and it breaks caching keys
# less predictably). Also: DatasetId and ReferenceGenomeId are GraphQL enums.
GENE_VARIANTS_QUERY = """
query GeneMissense($geneId: String, $geneSymbol: String,
                   $dataset: DatasetId!, $ref: ReferenceGenomeId!) {
  gene(gene_id: $geneId, gene_symbol: $geneSymbol, reference_genome: $ref) {
    gene_id
    canonical_transcript_id
    mane_select_transcript { ensembl_id ensembl_version }
    variants(dataset: $dataset) {
      variant_id
      pos
      ref
      alt
      rsids
      consequence
      consequence_in_canonical_transcript
      transcript_id
      transcript_version
      hgvsc
      hgvsp
      lof
      lof_filter
      lof_flags
      flags
      exome  { ac an filters }
      genome { ac an filters }
    }
  }
}
"""


def fetch_gene_variants_raw(fetcher: Fetcher, *, gene_id: str | None = None,
                            gene_symbol: str | None = None,
                            dataset: str = "gnomad_r4") -> dict:
    if not (gene_id or gene_symbol):
        raise ValueError("Need an Ensembl gene id or a gene symbol for gnomAD.")
    if dataset not in REFERENCE_FOR_DATASET:
        raise ValueError(f"Unknown dataset {dataset!r}; use one of {list(REFERENCE_FOR_DATASET)}")

    body = {
        "query": GENE_VARIANTS_QUERY,
        "variables": {"geneId": gene_id, "geneSymbol": None if gene_id else gene_symbol,
                      "dataset": dataset, "ref": REFERENCE_FOR_DATASET[dataset]},
    }
    data = fetcher.post_json(GNOMAD_API, body)

    # GraphQL reports errors INSIDE a 200 response. Check explicitly, and
    # drop the cached copy so the next run does not replay the failure.
    if data.get("errors"):
        fetcher.invalidate("POST", GNOMAD_API, body)
        msgs = "; ".join(e.get("message", str(e)) for e in data["errors"])
        raise RuntimeError(f"gnomAD GraphQL error: {msgs}")
    gene = (data.get("data") or {}).get("gene")
    if gene is None:
        fetcher.invalidate("POST", GNOMAD_API, body)
        raise RuntimeError(f"gnomAD returned no gene for {gene_id or gene_symbol}")
    return gene


# The output schema of missense_table, with dtypes. Applied explicitly when there
# are no rows: an empty DataFrame built from [] has no columns at all, and every
# later step (isoform check, join, sort) would fail with a KeyError.
MISSENSE_COLUMNS = {
    "variant_id": "object", "rsids": "object", "hgvsc": "object", "hgvsp": "object",
    "protein_change": "object", "uniprot_pos": "int64", "ref_aa": "object",
    "alt_aa": "object", "ac": "int64", "an": "int64", "af": "float64",
    "filters": "object", "pass_qc": "bool", "flags": "object",
}


def _sum_field(v: dict, field: str) -> int:
    return sum((v.get(s) or {}).get(field) or 0 for s in ("exome", "genome"))


def _filters(v: dict) -> list[str]:
    out: list[str] = []
    for s in ("exome", "genome"):
        out += (v.get(s) or {}).get("filters") or []
    return sorted(set(out))


def _variant_row(v: dict, change: ProteinChange) -> dict:
    """One gnomAD variant -> one table row (the MISSENSE_COLUMNS schema)."""
    ac, an = _sum_field(v, "ac"), _sum_field(v, "an")
    filters = _filters(v)
    return {
        "variant_id": v["variant_id"],       # chrom-pos-ref-alt on the dataset's genome build
        "rsids": ",".join(v.get("rsids") or []),
        "hgvsc": v.get("hgvsc"),
        "hgvsp": v.get("hgvsp"),
        "protein_change": change.short,
        "uniprot_pos": change.pos,           # verified against UniProt later, not assumed
        "ref_aa": change.ref,
        "alt_aa": change.alt,
        "ac": ac,
        "an": an,
        "af": ac / an if an else None,
        "filters": ",".join(filters),
        "pass_qc": not filters,
        "flags": ",".join(v.get("flags") or []),
    }


def _transcript(gene: dict) -> str:
    mane = gene.get("mane_select_transcript") or {}
    transcript = mane.get("ensembl_id") or gene.get("canonical_transcript_id")
    if not transcript:
        raise RuntimeError("gnomAD gene has neither MANE Select nor canonical transcript.")
    return transcript


def missense_table(gene: dict) -> tuple[pd.DataFrame, str, dict]:
    """Flatten the raw gene payload into one row per missense variant.

    Returns (table, transcript_used, stats). `stats` counts what was dropped
    and why. Always report what you threw away — silent filtering is how
    pipelines lie to their users.
    """
    transcript = _transcript(gene)

    stats = {"total_variants": 0, "not_missense": 0, "other_transcript": 0,
             "unparsable_hgvsp": 0, "kept": 0}
    rows = []
    for v in gene.get("variants") or []:
        stats["total_variants"] += 1
        if v.get("consequence") != "missense_variant":
            stats["not_missense"] += 1
            continue
        if v.get("transcript_id") != transcript:
            stats["other_transcript"] += 1
            continue
        change = parse_missense(v.get("hgvsp"))
        if change is None:
            stats["unparsable_hgvsp"] += 1
            continue
        rows.append(_variant_row(v, change))
        stats["kept"] += 1

    df = pd.DataFrame(rows, columns=list(MISSENSE_COLUMNS))
    if df.empty:
        df = df.astype(MISSENSE_COLUMNS)
    log.info("gnomAD: %d variants, %d missense on %s kept (dropped: %d not missense, "
             "%d other transcript, %d unparsable)", stats["total_variants"], stats["kept"],
             transcript, stats["not_missense"], stats["other_transcript"],
             stats["unparsable_hgvsp"])
    return df, transcript, stats


# ------------------------------------------------------------ typed table
# VEP consequence -> (HGVS kind to expect, variant_type label). The LoF set is
# gnomAD's own pLoF set (the consequences LOFTEE assesses). Splice-site and
# ablation variants are LoF but change no single residue (gnomAD gives no
# protein HGVS for them), so they cannot be placed on a structure; they are
# counted in the stats instead. Everything else (start/stop lost, in-frame
# indels, UTR, intron...) is outside the three labels and only counted.
VARIANT_TYPES = {
    "missense_variant": ("missense", "missense"),
    "synonymous_variant": ("synonymous", "synonymous"),
    "stop_gained": ("stop_gained", "LoF"),
    "frameshift_variant": ("frameshift", "LoF"),
    "splice_donor_variant": (None, "LoF"),
    "splice_acceptor_variant": (None, "LoF"),
    "transcript_ablation": (None, "LoF"),
}
TYPED_COLUMNS = {**MISSENSE_COLUMNS, "consequence": "object", "variant_type": "object",
                 "lof": "object", "lof_filter": "object", "lof_flags": "object"}


def typed_variant_table(gene: dict) -> tuple[pd.DataFrame, str, dict]:
    """Like missense_table, for missense, synonymous and LoF variants together.

    Missense rows are built exactly as in missense_table. variant_type is
    'missense', 'synonymous' or 'LoF'; `lof` is LOFTEE's confidence for LoF
    rows (HC = high, LC = low; empty when the payload has no LOFTEE field).
    Only variants with a protein position are kept; stats count the rest.
    """
    transcript = _transcript(gene)
    stats = {"total_variants": 0, "other_transcript": 0, "other_consequence": 0,
             "lof_without_protein_position": 0, "unparsable_hgvsp": 0, "kept": 0,
             "kept_by_type": {"missense": 0, "synonymous": 0, "LoF": 0}}
    rows = []
    for v in gene.get("variants") or []:
        stats["total_variants"] += 1
        if v.get("transcript_id") != transcript:
            stats["other_transcript"] += 1
            continue
        consequence = v.get("consequence")
        if consequence not in VARIANT_TYPES:
            stats["other_consequence"] += 1
            continue
        kind, vtype = VARIANT_TYPES[consequence]
        if kind is None:
            stats["lof_without_protein_position"] += 1
            continue
        change = parse_coding_change(v.get("hgvsp"), kind)
        if change is None:
            stats["unparsable_hgvsp"] += 1
            continue
        rows.append({**_variant_row(v, change), "consequence": consequence,
                     "variant_type": vtype, "lof": v.get("lof"),
                     "lof_filter": v.get("lof_filter"),
                     "lof_flags": v.get("lof_flags")})
        stats["kept"] += 1
        stats["kept_by_type"][vtype] += 1

    df = pd.DataFrame(rows, columns=list(TYPED_COLUMNS))
    if df.empty:
        df = df.astype(TYPED_COLUMNS)
    log.info("gnomAD typed: %d kept on %s (%s); %d LoF without a protein position, "
             "%d other consequence, %d unparsable", stats["kept"], transcript,
             ", ".join(f"{n} {t}" for t, n in stats["kept_by_type"].items()),
             stats["lof_without_protein_position"], stats["other_consequence"],
             stats["unparsable_hgvsp"])
    return df, transcript, stats
