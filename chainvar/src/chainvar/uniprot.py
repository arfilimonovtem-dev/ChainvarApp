"""UniProt: the biological reference frame.

WHY UNIPROT IS THE "HUB" COORDINATE SYSTEM
------------------------------------------
We have two worlds that do not share numbering:
  - gnomAD reports protein changes as HGVS on an Ensembl *transcript*
    (e.g. p.Ala316Thr on ENST00000373256), i.e. numbering of the translated
    MANE/canonical protein.
  - PDB reports residues in *author* numbering on a crystallised *construct*
    (possibly truncated, tagged, mutated, fused to T4L/BRIL...).
UniProt's canonical sequence is the natural meeting point: for the vast
majority of human genes the MANE Select protein IS the UniProt canonical
isoform, and PDB entries cross-reference UniProt in their metadata.
We never *assume* that equivalence, though — the pipeline verifies it by
checking that every gnomAD reference amino acid matches the UniProt sequence
(see gnomad.py / pipeline.py). Trust, but verify.

We use the UniProt REST API (rest.uniprot.org), JSON format, because it
gives us sequence + gene name + cross-references in ONE request.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from chainvar.net import Fetcher

log = logging.getLogger(__name__)

UNIPROT_URL = "https://rest.uniprot.org/uniprotkb/{acc}.json"


# A dataclass is a typed, self-documenting record. Compared with passing a raw
# dict around, typos become AttributeErrors immediately instead of KeyErrors
# three modules later, and your editor can autocomplete the fields.
# frozen=True makes it immutable: downstream code cannot accidentally edit it.
@dataclass(frozen=True)
class UniProtEntry:
    accession: str
    sequence: str
    gene_symbol: str | None
    organism: str | None
    ensembl_gene_ids: tuple[str, ...] = field(default_factory=tuple)
    ensembl_transcripts_canonical: tuple[str, ...] = field(default_factory=tuple)

    @property
    def length(self) -> int:
        return len(self.sequence)


def _strip_version(ensembl_id: str) -> str:
    """ENSG00000112164.6 -> ENSG00000112164 (gnomAD queries use unversioned IDs)."""
    return ensembl_id.split(".")[0]


def parse_uniprot_json(data: dict) -> UniProtEntry:
    """Turn the raw UniProt JSON into a UniProtEntry.

    Kept separate from the fetch function on purpose: a *pure* function (input
    -> output, no network) can be unit-tested with a saved JSON file. This
    "functional core, imperative shell" split is used in every module here.
    """
    acc = data["primaryAccession"]
    if data.get("entryType", "").lower().startswith("inactive"):
        # Merged/obsolete accessions still resolve but carry no sequence.
        raise ValueError(f"UniProt entry {acc} is inactive (merged or deleted).")

    seq = data["sequence"]["value"]

    genes = data.get("genes") or []
    symbol = None
    if genes and "geneName" in genes[0]:
        symbol = genes[0]["geneName"]["value"]

    organism = (data.get("organism") or {}).get("scientificName")

    gene_ids: list[str] = []
    canonical_tx: list[str] = []
    for xref in data.get("uniProtKBCrossReferences", []):
        if xref.get("database") != "Ensembl":
            continue
        props = {p["key"]: p["value"] for p in xref.get("properties", [])}
        if "GeneId" in props:
            gene_ids.append(_strip_version(props["GeneId"]))
        # Ensembl xrefs are per transcript. 'isoformId' tells which UniProt
        # isoform that transcript encodes; "<ACC>-1" is (usually) canonical.
        # Entries with a single isoform omit isoformId entirely.
        iso = xref.get("isoformId")
        if iso is None or iso == f"{acc}-1":
            canonical_tx.append(_strip_version(xref["id"]))

    # dict.fromkeys(...) de-duplicates while preserving order (unlike set()).
    return UniProtEntry(
        accession=acc,
        sequence=seq,
        gene_symbol=symbol,
        organism=organism,
        ensembl_gene_ids=tuple(dict.fromkeys(gene_ids)),
        ensembl_transcripts_canonical=tuple(dict.fromkeys(canonical_tx)),
    )


def fetch_uniprot(acc: str, fetcher: Fetcher) -> UniProtEntry:
    acc = acc.strip().upper()
    entry = parse_uniprot_json(fetcher.get_json(UNIPROT_URL.format(acc=acc)))
    log.info("UniProt %s: gene=%s, length=%d, Ensembl genes=%s",
             entry.accession, entry.gene_symbol, entry.length, entry.ensembl_gene_ids)
    return entry
