"""python -m lesto: the same as the `lesto` command (TKT-62)."""
import sys

from lesto.cli import main

sys.exit(main())
