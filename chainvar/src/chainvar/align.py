"""Alignment: build the UniProt <-> PDB-SEQRES residue map.

This is the generalised, tested version of what you did by hand in the
"mapping residues onto protein alignment" session:
  global alignment, BLOSUM62, gap open -10 / extend -0.5, FREE END GAPS.

Recap of the reasoning, because you will be asked to defend it:
  * Global with free end gaps (end_gap_score = 0): the construct may cover
    only part of UniProt (a domain) or carry terminal tags; those overhangs
    should cost nothing. Internal gaps still cost, so the aligner will not
    shred the sequence to chase a few identities.
  * BLOSUM62 instead of identity scoring: engineered point mutations
    (e.g. thermostabilising Ala substitutions) should still align in place.
  * We align against the SEQRES (full construct), not only the observed
    residues. Aligning only observed residues creates artificial internal
    gaps wherever a loop is disordered, which can mis-place short segments.
    Observed/unobserved is just a column we carry along.

ALTERNATIVE YOU SHOULD KNOW: SIFTS (PDBe) publishes curated residue-level
PDB<->UniProt mappings. A good pipeline cross-checks against it. We start
with our own alignment because (a) it works for brand-new entries before
SIFTS updates, (b) it tells you *why* positions differ, and (c) it is the
method you already understand. SIFTS cross-check is on the roadmap.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import pandas as pd
from Bio.Align import PairwiseAligner, substitution_matrices

log = logging.getLogger(__name__)

# Loading the matrix once at import time: it never changes, and creating it
# per call would be wasted work in batch mode.
_BLOSUM62 = substitution_matrices.load("BLOSUM62")
_ALPHABET = set(_BLOSUM62.alphabet)


def _sanitize(seq: str) -> str:
    """Replace letters BLOSUM62 doesn't know (e.g. U = selenocysteine, O =
    pyrrolysine) with X, instead of crashing the aligner."""
    return "".join(c if c in _ALPHABET else "X" for c in seq.upper())


def make_aligner() -> PairwiseAligner:
    aligner = PairwiseAligner()
    aligner.mode = "global"
    aligner.substitution_matrix = _BLOSUM62
    aligner.open_gap_score = -10
    aligner.extend_gap_score = -0.5
    # Set end gaps AFTER internal gaps: in Biopython the end-gap setters
    # override the corresponding attributes for terminal gaps only.
    aligner.end_gap_score = 0
    return aligner


# Minimum run of consecutive identical residues that "anchors" each end of the
# alignment. See _trim_unanchored_ends for why this exists.
ANCHOR_RUN = 3


def _trim_unanchored_ends(rm: pd.DataFrame, run: int = ANCHOR_RUN) -> None:
    """Un-map aligned pairs at the alignment ends that are not anchored by identity.

    THE ARTIFACT (found by the synthetic test, and real in practice):
    with free end gaps, a tag "GSH" in front of construct residue T3 aligns as
        UniProt  -MKTAY      instead of     ---MKTAY  (impossible without an
        PDB      GSHTAY                     GSH--TAY   internal gap, cost -10)
    i.e. tag S,H get paired with UniProt M1,K2 as two mismatches (cost -2),
    because that is cheaper than opening an internal gap. Same thing happens
    at the C-terminus. Left alone, gnomAD variants at M1/K2 would be mapped
    onto TAG residues — plausible-looking and completely wrong.

    THE FIX: walk inward from each end of the aligned region; until we meet
    `run` consecutive identities, treat aligned pairs as unreliable: drop
    their UniProt position and mark them 'unanchored_end'. Genuine engineered
    mutations sit *inside* identical context and are untouched.
    Modifies `rm` in place (it is our own fresh copy).
    """
    aligned = rm.index[rm["uniprot_pos"].notna()].tolist()
    if len(aligned) < run:
        return
    is_match = (rm.loc[aligned, "map_status"] == "match").tolist()

    def first_anchor(flags: list[bool]) -> int | None:
        for i in range(len(flags) - run + 1):
            if all(flags[i:i + run]):
                return i
        return None

    start = first_anchor(is_match)
    end_from_back = first_anchor(is_match[::-1])
    if start is None or end_from_back is None:
        return  # no anchor at all: leave as is; low identity will trigger a warning
    drop = aligned[:start] + (aligned[len(aligned) - end_from_back:] if end_from_back else [])
    if drop:
        rm.loc[drop, "uniprot_pos"] = pd.NA
        rm.loc[drop, "uniprot_aa"] = None
        rm.loc[drop, "map_status"] = "unanchored_end"
        log.info("Un-mapped %d unanchored terminal residue(s) (likely tag/linker)", len(drop))


@dataclass
class AlignmentResult:
    residue_map: pd.DataFrame   # chain residues + uniprot_pos/uniprot_aa/status
    alignment_text: str         # human-readable alignment, written to disk
    score: float
    identities: int
    mismatches: int
    gaps: int
    aligned_pairs: int

    @property
    def identity(self) -> float:
        """Identity over aligned (non-gap) pairs — NOT over full length.
        A 300-residue construct of a 1000-residue protein can be 100%
        identical; dividing by 1000 would make it look like a bad match."""
        return self.identities / self.aligned_pairs if self.aligned_pairs else 0.0


def align_chain_to_uniprot(uniprot_seq: str, chain_residues: pd.DataFrame) -> AlignmentResult:
    """Align UniProt (target, sequence A) to the PDB chain SEQRES (query, B).

    ORDER MATTERS. In Biopython, aligner.align(A, B) puts A first in every
    coordinate structure. We fix: A = UniProt, B = PDB, everywhere in this
    module. Mixing them up silently swaps your numbering — the bug you met
    in the earlier session.
    """
    pdb_seq = "".join(chain_residues["pdb_aa"])
    a, b = _sanitize(uniprot_seq), _sanitize(pdb_seq)

    aligner = make_aligner()
    # align() is lazy and may represent *millions* of co-optimal alignments.
    # Never list() it. Index [0] gives one optimal alignment.
    best = aligner.align(a, b)[0]
    counts = best.counts()

    # best.aligned -> (blocks_in_A, blocks_in_B); each block is (start, end),
    # half-open like Python slices. Inside a block, positions map 1:1.
    # We expand blocks into an explicit dict: pdb_index -> uniprot_index.
    pdb_to_uni: dict[int, int] = {}
    for (a0, _a1), (b0, b1) in zip(*best.aligned, strict=True):
        for offset in range(b1 - b0):
            pdb_to_uni[b0 + offset] = a0 + offset

    rm = chain_residues.copy()
    uni_idx = rm["seq_index"].map(pdb_to_uni)            # NaN where PDB residue is unaligned
    rm["uniprot_pos"] = (uni_idx + 1).astype("Int64")   # +1: UniProt numbering is 1-based
    rm["uniprot_aa"] = [uniprot_seq[int(i)] if pd.notna(i) else None for i in uni_idx]

    def status(row) -> str:
        if pd.isna(row["uniprot_pos"]):
            return "not_in_uniprot"   # tag, linker, fusion partner, insertion
        if row["pdb_aa"] == row["uniprot_aa"]:
            return "match"
        return "mismatch"             # engineered mutation, conflict, or natural variant
    rm["map_status"] = rm.apply(status, axis=1)
    _trim_unanchored_ends(rm)

    # Stats are computed from the FINAL (trimmed) map, not from the raw
    # alignment, so the reported identity describes the mapping we actually use.
    n_match = int((rm["map_status"] == "match").sum())
    n_mism = int((rm["map_status"] == "mismatch").sum())
    result = AlignmentResult(
        residue_map=rm,
        alignment_text=f"score={best.score}\n{best}",
        score=float(best.score),
        identities=n_match,
        mismatches=n_mism,
        gaps=counts.gaps,
        aligned_pairs=n_match + n_mism,
    )
    log.info("Alignment: score=%.1f, identity=%.1f%% over %d aligned pairs, "
             "%d mismatches, %d PDB residues not in UniProt",
             result.score, 100 * result.identity, result.aligned_pairs,
             result.mismatches, int((rm["map_status"] == "not_in_uniprot").sum()))
    return result
