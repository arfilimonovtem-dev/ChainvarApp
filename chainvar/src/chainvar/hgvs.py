"""Parse protein-level HGVS strings (the 'p.' notation).

parse_missense is the strict missense parser the main tables rely on.
parse_coding_change (bottom) reads the other classes chainvar labels:
synonymous, stop gained and frameshift.

HGVS protein syntax for a substitution:  p.<Ref3><position><Alt3>
    p.Ala316Thr   -> ref A, position 316, alt T
Things that look similar but are NOT missense, and must be rejected:
    p.Ala316=        synonymous
    p.Ala316Ter / *  nonsense (stop gained)
    p.Met1?          start lost / unknown
    p.Ala316fs...    frameshift
    p.Ala316_Gly318del, ...dup, ...delinsXyz   indels
    p.(Ala316Thr)    predicted consequence in parentheses (allowed; we strip them)

Why a strict regex instead of a full HGVS library (e.g. `hgvs`)? We only
need ONE pattern, and anything that does not fit it is, by definition, not
the simple missense change we want. Rejecting loudly is the right default.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from Bio.Data.IUPACData import protein_letters_1to3, protein_letters_3to1

# Biopython's table uses 'Ala' style keys. Ter/stop is deliberately absent,
# so a nonsense variant fails the lookup and is rejected below.
_THREE_TO_ONE = {k.capitalize(): v for k, v in protein_letters_3to1.items()}

# ^ and $ anchor the whole string: "p.Ala316ThrfsTer5" must NOT match.
_MISSENSE_RE = re.compile(r"^p\.\(?([A-Z][a-z]{2})(\d+)([A-Z][a-z]{2})\)?$")


class ProteinChange(NamedTuple):
    ref: str   # one-letter
    pos: int   # 1-based protein position on the transcript's protein
    alt: str   # one-letter

    @property
    def short(self) -> str:
        return f"{self.ref}{self.pos}{self.alt}"   # e.g. A316T


def parse_missense(hgvsp: str | None) -> ProteinChange | None:
    """Return a ProteinChange for a simple missense HGVS string, else None.

    Returning None (not raising) is a deliberate choice here: gnomAD returns
    thousands of variants and most non-missense ones are expected, not errors.
    """
    if not hgvsp:
        return None
    # gnomAD sometimes returns "ENSP00000...:p.Ala2Ser"; keep only the p. part.
    hgvsp = hgvsp.split(":")[-1].strip()
    m = _MISSENSE_RE.match(hgvsp)
    if not m:
        return None
    ref3, pos, alt3 = m.groups()
    ref, alt = _THREE_TO_ONE.get(ref3), _THREE_TO_ONE.get(alt3)
    if ref is None or alt is None or ref == alt:
        return None
    return ProteinChange(ref, int(pos), alt)


# ---------------------------------------------------------- typed changes
# The same notation for the other coding classes chainvar labels. gnomAD's own
# spellings, seen in real payloads (GLP1R, gnomAD v4), are listed first:
#   synonymous   p.Ala2Ala   (HGVS also allows p.Ala2=)
#   stop gained  p.Gln26Ter  (HGVS also allows p.Gln26*)
#   frameshift   p.Gly3AlafsTer48, p.Gly3fs, and p.Met1? / p.Ala2? when the
#                protein effect cannot be predicted (frameshift near the start)
# The consequence (VEP's call) says which pattern to expect, and the HGVS must
# then fit THAT pattern. A disagreement (e.g. VEP says stop_gained, HGVS reads
# like a missense) returns None and is counted as unparsable, not guessed.
_SUB_ANY_RE = re.compile(r"^p\.\(?([A-Z][a-z]{2})(\d+)([A-Z][a-z]{2}|=|\*)\)?$")
_FRAMESHIFT_RE = re.compile(r"^p\.\(?([A-Z][a-z]{2})(\d+)(?:[A-Z][a-z]{2})?(?:fs\S*|\?)\)?$")

STOP = "*"         # alt of a stop-gained change (HGVS one-letter code for Ter)
FRAMESHIFT = "fs"  # alt of a frameshift: no single new residue exists

CODING_KINDS = ("missense", "synonymous", "stop_gained", "frameshift")


def parse_coding_change(hgvsp: str | None, kind: str) -> ProteinChange | None:
    """ProteinChange for an HGVS string of the given kind, else None.

    kind is one of CODING_KINDS. alt is one-letter for missense, equal to ref
    for synonymous, STOP ('*') for stop gained and FRAMESHIFT ('fs') for a
    frameshift, so ProteinChange.short reads A316T, A316A, Q26*, G3fs.
    """
    if kind not in CODING_KINDS:
        raise ValueError(f"Unknown kind {kind!r}; use one of {CODING_KINDS}")
    if kind == "missense":
        return parse_missense(hgvsp)
    if not hgvsp:
        return None
    hgvsp = hgvsp.split(":")[-1].strip()
    if kind == "frameshift":
        m = _FRAMESHIFT_RE.match(hgvsp)
        ref = _THREE_TO_ONE.get(m.group(1)) if m else None
        return ProteinChange(ref, int(m.group(2)), FRAMESHIFT) if ref else None
    m = _SUB_ANY_RE.match(hgvsp)
    if not m:
        return None
    ref3, pos, alt3 = m.groups()
    ref = _THREE_TO_ONE.get(ref3)
    if ref is None:
        return None
    if kind == "synonymous" and alt3 in ("=", ref3):
        return ProteinChange(ref, int(pos), ref)
    if kind == "stop_gained" and alt3 in ("Ter", "*"):
        return ProteinChange(ref, int(pos), STOP)
    return None


def three_letter(aa: str) -> str:
    """One-letter code as used in the tables -> HGVS three-letter code for
    display: 'A' -> 'Ala', STOP -> 'Ter', FRAMESHIFT -> 'fs'."""
    if aa == STOP:
        return "Ter"
    if aa == FRAMESHIFT:
        return "fs"
    return protein_letters_1to3.get(aa, aa)
