"""Module execution entrypoint for `python -m eoa`."""

import sys

from eoa.cli import main

if __name__ == "__main__":
    sys.exit(main())

