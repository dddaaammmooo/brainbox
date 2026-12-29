"""``compumedics <device> <command> ...`` entry point.

Each device subpackage provides ``acquisition.compumedics.<device>.cli.register(subparsers)``,
which adds one sub-command (named after the device) with its own actions.
"""

from __future__ import annotations

import argparse
import importlib
import logging
import sys
from collections.abc import Sequence

#: Subpackages with a ``cli`` module, in the order of the help text.
DEVICES: tuple[str, ...] = ("grael", "neuvo", "siesta", "eseries", "nuamps", "synamps")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the vendor command line and return the process exit code.

    Args:
        argv: Arguments without the program name; ``None`` takes them from ``sys.argv``.
    """
    parser = argparse.ArgumentParser(prog="compumedics", description="Tools for Compumedics amplifiers.")
    parser.add_argument("-v", "--verbose", action="store_true", help="log protocol traffic")
    sub = parser.add_subparsers(dest="device", required=True)
    for name in DEVICES:
        importlib.import_module(f"{__package__}.{name}.cli").register(sub)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
