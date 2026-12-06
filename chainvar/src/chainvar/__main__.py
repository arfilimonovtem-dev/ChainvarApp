"""Allows `python -m chainvar ...` as an alternative to the `chainvar` command.

Useful when the venv's bin/ is not on PATH, or when debugging with
`python -m pdb -m chainvar ...`.
"""

from chainvar.cli import main

raise SystemExit(main())
