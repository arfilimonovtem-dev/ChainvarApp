"""chainvar — map gnomAD missense variants onto chains of PDB structures.

Package layout (each module has ONE job; the pipeline module glues them):

    net.py       HTTP session: retries, per-host rate limiting, on-disk cache
    uniprot.py   fetch a UniProt entry (canonical sequence, gene, Ensembl xrefs)
    pdb.py       fetch an mmCIF, extract one chain's SEQRES with author numbering,
                 infer the UniProt accession, compute interface residues
    align.py     align UniProt vs PDB chain -> per-residue coordinate map
    hgvs.py      parse protein HGVS strings like "p.Ala2Ser"
    gnomad.py    fetch missense variants for a gene from the gnomAD GraphQL API
    pipeline.py  orchestration: inputs -> joined tables -> files on disk
    cli.py       command-line interface (argparse)
"""

__version__ = "0.1.0"
