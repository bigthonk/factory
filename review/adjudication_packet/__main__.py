"""CLI entrypoint for `python3 -m review.adjudication_packet`."""
import sys

from .packet import main

if __name__ == "__main__":
    sys.exit(main())
