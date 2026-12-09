"""Allow ``python -m ytgrab``."""

import sys

from ytgrab.cli import main

if __name__ == "__main__":
    sys.exit(main())
