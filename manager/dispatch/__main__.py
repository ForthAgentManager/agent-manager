"""Module entry point for `py -3.11 -B -m dispatch ...`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
