"""PDB side: get ONE chain's sequence, with every numbering system it carries.

THE THREE NUMBERINGS OF A PDB RESIDUE (the #1 source of silent bugs)
--------------------------------------------------------------------
Look at your screenshot of 7KI0: "Chain F [auth R]". That single label hides
two chain naming schemes, and residues have the same problem:

  label_asym_id / label_seq_id   ("F", 1..N)
      Assigned by the wwPDB. label_seq_id is a clean 1..N index into the
      SEQRES (the full construct sequence that was in the tube), including
      residues never seen in the density.
  auth_asym_id / auth_seq_id     ("R", e.g. 24..422, maybe 52A, 52B...)
      Chosen by the depositing authors. Usually *tries* to follow UniProt
      numbering, but may be offset, skip numbers or use insertion codes.
      This is what papers, PyMOL and the RCSB 3D viewer show you.
  UniProt position
      Not in the coordinates at all. Must be obtained by alignment (what we
      do) or from SIFTS.

The mmCIF category `_pdbx_poly_seq_scheme` is the Rosetta stone: one row per
SEQRES residue with BOTH label and auth identifiers, and '?' for residues
that were not modelled. That is why we download mmCIF and not FASTA:
the FASTA has the sequence but none of the numbering, and the legacy .pdb
format cannot represent very large entries at all.

Columns we use from _pdbx_poly_seq_scheme:
    asym_id        label chain        (e.g. F)
    entity_id      which molecule type (receptor, Gs alpha, peptide, ...)
    seq_id         label_seq_id, 1-based index in SEQRES
    mon_id         residue name in SEQRES (3-letter, e.g. ALA, MSE)
    pdb_seq_num    author residue number (filled even for unobserved residues)
    pdb_mon_id     residue name in coordinates, or '?' if NOT observed
    pdb_strand_id  author chain        (e.g. R)
    pdb_ins_code   insertion code, '.' if none
"""

from __future__ import annotations

import functools
import io
import logging
from dataclasses import dataclass

import pandas as pd
from Bio.Data.PDBData import protein_letters_3to1_extended
from Bio.PDB import MMCIFParser, NeighborSearch
from Bio.PDB.MMCIF2Dict import MMCIF2Dict

from chainvar.net import Fetcher

log = logging.getLogger(__name__)

MMCIF_URL = "https://files.rcsb.org/download/{pdb_id}.cif"


@dataclass
class ChainSequence:
    """Everything we know about one polymer chain, in residue order."""

    pdb_id: str
    auth_chain: str        # what the user typed / what papers use, e.g. "R"
    label_chain: str       # wwPDB internal id, e.g. "F"
    entity_id: str
    residues: pd.DataFrame  # one row per SEQRES residue, see _chain_table()

    @property
    def sequence(self) -> str:
        # The SEQRES sequence in one-letter code, index 0 == label_seq_id 1.
        return "".join(self.residues["pdb_aa"])

    @property
    def n_observed(self) -> int:
        return int(self.residues["observed"].sum())


# ---------------------------------------------------------------- fetching
def fetch_mmcif_text(pdb_id: str, fetcher: Fetcher) -> str:
    return fetcher.get_text(MMCIF_URL.format(pdb_id=pdb_id.upper()))


def parse_cif_dict(cif_text: str) -> dict[str, list[str]]:
    # MMCIF2Dict accepts a file handle; StringIO lets us parse from memory.
    return MMCIF2Dict(io.StringIO(cif_text))


def _as_list(value) -> list[str]:
    """MMCIF2Dict quirk: looped categories give lists, single rows also give
    1-element lists in recent Biopython, but be defensive anyway."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def three_to_one(resname: str) -> str:
    """ALA -> A, MSE (selenomethionine) -> M, unknown -> X.

    The *extended* table maps hundreds of modified residues to their parent
    amino acid. Mapping MSE to M (not X) matters: otherwise every SeMet
    crystal structure would show fake 'mismatches' against UniProt.
    """
    return protein_letters_3to1_extended.get(resname.upper(), "X")


# ------------------------------------------------------- chain resolution
def poly_seq_scheme(cif: dict) -> pd.DataFrame:
    """Load _pdbx_poly_seq_scheme into a DataFrame (all polymer chains)."""
    prefix = "_pdbx_poly_seq_scheme."
    cols = ["asym_id", "entity_id", "seq_id", "mon_id", "pdb_seq_num",
            "pdb_mon_id", "pdb_strand_id", "pdb_ins_code"]
    missing = [c for c in cols if prefix + c not in cif]
    if missing:
        raise ValueError(f"mmCIF lacks _pdbx_poly_seq_scheme fields: {missing}")
    df = pd.DataFrame({c: _as_list(cif[prefix + c]) for c in cols})
    df["seq_id"] = df["seq_id"].astype(int)
    return df


def chain_id_table(scheme: pd.DataFrame) -> pd.DataFrame:
    """auth <-> label chain correspondence, handy for error messages."""
    return (scheme[["pdb_strand_id", "asym_id", "entity_id"]]
            .drop_duplicates()
            .rename(columns={"pdb_strand_id": "auth_chain", "asym_id": "label_chain"})
            .reset_index(drop=True))


def resolve_chain(scheme: pd.DataFrame, chain: str) -> tuple[str, str, str]:
    """Return (auth_chain, label_chain, entity_id) for a user-supplied chain id.

    Policy: interpret the id as an AUTHOR chain first (that is what humans
    see in papers and viewers). Fall back to label chain only if no author
    chain has that name. If neither exists, fail with the full table so the
    user can fix the input immediately — a good error message is a feature.
    """
    table = chain_id_table(scheme)
    hit = table[table["auth_chain"] == chain]
    if hit.empty:
        hit = table[table["label_chain"] == chain]
        if not hit.empty:
            log.warning("Chain '%s' is not an author chain id; using it as a label "
                        "chain id (auth chain = '%s').", chain, hit.iloc[0]["auth_chain"])
    if hit.empty:
        raise ValueError(f"Chain '{chain}' not found. Available polymer chains:\n"
                         f"{table.to_string(index=False)}")
    row = hit.iloc[0]
    return row["auth_chain"], row["label_chain"], row["entity_id"]


def _chain_table(scheme: pd.DataFrame, label_chain: str) -> pd.DataFrame:
    sub = scheme[scheme["asym_id"] == label_chain].copy()

    # Microheterogeneity: when two residue types were modelled at the same
    # position, the scheme has two rows with the same seq_id. Keep the first
    # so that seq_id stays a unique key (otherwise every index shifts by one
    # after that point — exactly the kind of bug that is invisible in output).
    sub = sub.drop_duplicates(subset="seq_id", keep="first").sort_values("seq_id")

    out = pd.DataFrame({
        "seq_index": range(len(sub)),                # 0-based, for Python strings
        "label_seq_id": sub["seq_id"].to_numpy(),
        "resname": sub["mon_id"].to_numpy(),
        "pdb_aa": [three_to_one(r) for r in sub["mon_id"]],
        "auth_seq_id": (pd.to_numeric(sub["pdb_seq_num"], errors="coerce")
                        .astype("Int64").to_numpy()),
        "ins_code": sub["pdb_ins_code"].replace({".": "", "?": ""}).to_numpy(),
        "observed": (sub["pdb_mon_id"] != "?").to_numpy(),
    })
    # A human-friendly residue label: "123" or "52A" (with insertion code).
    out["auth_label"] = out["auth_seq_id"].astype(str) + out["ins_code"]
    return out


def load_chain(cif: dict, pdb_id: str, chain: str) -> ChainSequence:
    scheme = poly_seq_scheme(cif)
    auth, label, entity = resolve_chain(scheme, chain)
    residues = _chain_table(scheme, label)
    cs = ChainSequence(pdb_id=pdb_id.upper(), auth_chain=auth, label_chain=label,
                       entity_id=entity, residues=residues)
    log.info("%s chain %s [label %s, entity %s]: %d SEQRES residues, %d observed",
             cs.pdb_id, auth, label, entity, len(residues), cs.n_observed)
    return cs


def entity_descriptions(cif: dict) -> dict[str, str]:
    """entity_id -> molecule name from _entity, e.g. {'5': 'Semaglutide', ...}."""
    return dict(zip(_as_list(cif.get("_entity.id")),
                    _as_list(cif.get("_entity.pdbx_description")), strict=False))


# ------------------------------------------------------ UniProt inference
def uniprot_accessions_for_entity(cif: dict, entity_id: str) -> list[str]:
    """Read the depositor-declared UniProt reference(s) for an entity.

    `_struct_ref` links each entity to external sequence databases; db_name
    'UNP' means UniProt. A chimeric construct (receptor fused to T4 lysozyme
    or BRIL) can list SEVERAL accessions for one entity — we return all and
    let the caller decide (the CLI asks the user to pick with --uniprot).
    """
    p = "_struct_ref."
    names = _as_list(cif.get(p + "db_name"))
    ents = _as_list(cif.get(p + "entity_id"))
    accs = _as_list(cif.get(p + "pdbx_db_accession"))
    found = [a for n, e, a in zip(names, ents, accs, strict=False)
             if n == "UNP" and e == entity_id]
    return list(dict.fromkeys(found))


# ---------------------------------------------------- interface residues
def polymer_residue_keys(cif: dict) -> set[tuple[str, int, str]]:
    """(auth_chain, auth_seq_id, ins_code) of every residue of a POLYMER entity.

    Source: _pdbx_poly_seq_scheme, which lists polymer residues only. This is
    the reliable way to tell a chain's own residues apart from the waters and
    non-polymer ligands that depositors file under the same author chain id.
    Biopython's hetero flag cannot do it: modified polymer residues (AIB, MSE)
    are HETATM records with an 'H_' flag, exactly like a free ligand.
    """
    scheme = poly_seq_scheme(cif)
    nums = pd.to_numeric(scheme["pdb_seq_num"], errors="coerce")
    icodes = scheme["pdb_ins_code"].replace({".": "", "?": ""})
    return {(ch, int(n), ic)
            for ch, n, ic in zip(scheme["pdb_strand_id"], nums, icodes, strict=True)
            if pd.notna(n)}


@functools.lru_cache(maxsize=2)
def first_model(cif_text: str):
    """Biopython model 1 of an mmCIF text (NMR entries have many models).

    Parsing a large entry takes seconds, and a run needs the coordinates twice
    (contacts, VMD export). The cache keeps the last two entries; callers must
    not modify the returned object.
    """
    parser = MMCIFParser(QUIET=True)  # QUIET: don't spam warnings about every odd atom
    structure = parser.get_structure("s", io.StringIO(cif_text))
    return next(structure.get_models())


def interface_residues(cif_text: str, target_auth_chain: str,
                       partner_auth_chains: list[str], cutoff: float = 4.5,
                       include_ligands: bool = False, cif: dict | None = None,
                       ) -> set[tuple[int, str]]:
    """Residues of the target chain with any heavy atom within `cutoff` Å of
    any heavy atom of the partner chain(s).

    Returns a set of (auth_seq_id, ins_code) — author numbering, because
    Biopython's structure objects use author chain ids and numbers by default.

    Why 4.5 Å? It is a common, slightly generous heavy-atom contact cutoff:
    it captures H-bonds (~2.7–3.3 Å), salt bridges (< 4 Å) and most van der
    Waals contacts (~3.5–4.5 Å). Make it a parameter, never a buried constant,
    because reviewers WILL ask how the result changes at 4.0 or 5.0 Å.

    Why NeighborSearch? It builds a KD-tree once, so each query is ~O(log n)
    instead of comparing every atom pair (O(n*m)) — matters for big complexes.

    WHAT COUNTS AS "THE PARTNER"
    An author chain id groups more than the polymer. In 7KI0, auth chain P
    holds the semaglutide peptide (entity 5, including the modified residue
    AIB8), its linker WF1 (entity 7, a non-polymer) and two waters (entity 8).
    Counting the waters would report water-mediated neighbours (GLP1R E364)
    as drug contacts. So:
      * polymer residues, standard or modified, always count;
      * waters never count;
      * non-polymer ligands count only with include_ligands=True
        (CLI: --partner-ligands). In 7KI0 that adds P137, which touches WF1.
    Target residues are restricted to polymer residues too, because only
    those exist in the residue map.

    cif : the parsed mmCIF dict (parse_cif_dict), passed in to avoid parsing
          the file twice. Parsed from cif_text when omitted.
    """
    return interface_by_chain(cif_text, partner_auth_chains, cutoff, include_ligands, cif,
                              targets=[target_auth_chain])[target_auth_chain]


def interface_by_chain(cif_text: str, partner_auth_chains: list[str], cutoff: float = 4.5,
                       include_ligands: bool = False, cif: dict | None = None,
                       targets: list[str] | None = None,
                       ) -> dict[str, set[tuple[int, str]]]:
    """interface_residues for several target chains at once: {auth_chain: contacts}.

    targets=None means every polymer chain in the coordinates except the
    partners. That answers "which chains does this drug touch?" (see
    pipeline.run_partner_job). The partner definition and the cutoff are those
    of interface_residues; the KD-tree over the partner is built only once.
    """
    if cif is None:
        cif = parse_cif_dict(cif_text)
    polymer = polymer_residue_keys(cif)

    model = first_model(cif_text)

    chain_ids = {c.id for c in model}
    if targets is None:
        targets = sorted({ch for ch, _, _ in polymer} & chain_ids - set(partner_auth_chains))
    for ch in [*targets, *partner_auth_chains]:
        if ch not in chain_ids:
            raise ValueError(f"Chain '{ch}' not in coordinates; have {sorted(chain_ids)}")
    # A chain is always within any cutoff of itself: as its own partner, the
    # whole chain would come back as "interface". Seen in practice: --chain F
    # --partners R in 7KI0, where label F IS author R (384 residues, not 46).
    own = [ch for ch in targets if ch in partner_auth_chains]
    if own:
        raise ValueError(f"Chain {_describe_chains(cif, own)} would be its own partner: every "
                         "residue touches itself, so the whole chain would count as interface. "
                         "A partner must be a different chain. Polymer chains in this entry: "
                         f"{_describe_chains(cif)}")

    def is_polymer(chain_id: str, res) -> bool:
        # res.id = (hetero_flag, resseq, icode), e.g. (' ', 31, ' '), ('H_AIB', 8, ' ')
        _, resseq, icode = res.id
        return (chain_id, int(resseq), icode.strip()) in polymer

    def is_partner(chain_id: str, res) -> bool:
        if res.id[0] == "W":
            return False  # waters are never "the partner"
        return include_ligands or is_polymer(chain_id, res)

    partner_atoms = [a for ch in partner_auth_chains for res in model[ch]
                     if is_partner(ch, res) for a in res if a.element != "H"]
    if not partner_atoms:
        hint = "" if include_ligands else "; for a ligand-only partner use --partner-ligands"
        raise ValueError(f"Partner chain(s) {partner_auth_chains} have no polymer atoms{hint}")
    ns = NeighborSearch(partner_atoms)

    result: dict[str, set[tuple[int, str]]] = {}
    for target in targets:
        contacts: set[tuple[int, str]] = set()
        for res in model[target]:
            if not is_polymer(target, res):
                continue  # waters and ligands filed under the target chain
            _, resseq, icode = res.id
            for atom in res:
                if atom.element == "H":
                    continue
                if ns.search(atom.coord, cutoff, level="A"):
                    contacts.add((int(resseq), icode.strip()))
                    break  # one contact is enough to call the residue "interface"
        log.log(logging.INFO if contacts else logging.DEBUG,
                "Interface %s vs %s at %.1f Å: %d residues",
                target, ",".join(partner_auth_chains), cutoff, len(contacts))
        result[target] = contacts
    return result


def _describe_chains(cif: dict, auth_chains: list[str] | None = None) -> str:
    """'R [label F] Glucagon-like peptide 1 receptor, P [label E] Semaglutide', for messages.
    All polymer chains when auth_chains is None."""
    table = chain_id_table(poly_seq_scheme(cif)).drop_duplicates("auth_chain")
    names = entity_descriptions(cif)
    if auth_chains is not None:
        table = table[table["auth_chain"].isin(auth_chains)]
    return ", ".join(f"{r.auth_chain} [label {r.label_chain}] {names.get(r.entity_id) or '?'}"
                     for r in table.itertuples())


def resolve_auth_chains(cif: dict, chains: list[str]) -> list[str]:
    """User-supplied chain ids -> author chain ids, for any chain that has atoms.

    Same policy as resolve_chain: an AUTHOR id first, a LABEL id as fallback
    (with a warning). It reads _atom_site rather than _pdbx_poly_seq_scheme,
    so it also knows label chains of ligands and waters. RCSB shows
    "E [auth P]" for semaglutide in 7KI0: 'P' and 'E' both give 'P'.
    Collisions resolve to the author id: in 7KI0 'G' is the G-gamma chain
    (author G), not the WF1 ligand (label G, author P).
    """
    auth = _as_list(cif.get("_atom_site.auth_asym_id"))
    label = _as_list(cif.get("_atom_site.label_asym_id"))
    label_to_auth = dict(zip(label, auth, strict=True))  # a label chain has one author chain
    known_auth = set(auth)
    resolved: list[str] = []
    for ch in chains:
        if ch in known_auth:
            resolved.append(ch)
        elif ch in label_to_auth:
            log.warning("Chain '%s' is not an author chain id; using it as a label chain id "
                        "(auth chain = '%s').", ch, label_to_auth[ch])
            resolved.append(label_to_auth[ch])
        else:
            pairs = ", ".join(f"{lab}->{a}" for lab, a in sorted(set(zip(label, auth))))
            raise ValueError(f"Chain '{ch}' not found in coordinates (label -> author: {pairs})")
    return list(dict.fromkeys(resolved))
