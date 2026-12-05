"""``compumedics <device> <command> ...`` entry point.

Each device subpackage provides ``compumedics.<device>.cli.register(subparsers)``,
which adds one sub-command (named after the device) with its own actions.
"""

import argparse
import importlib
import logging
import sys

DEVICES = ("grael", "neuvo", "siesta", "eseries", "nuamps", "synamps")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="compumedics", description=__doc__.splitlines()[0])
    parser.add_argument("-v", "--verbose", action="store_true", help="log protocol traffic")
    sub = parser.add_subparsers(dest="device", required=True)
    for name in DEVICES:
        try:
            mod = importlib.import_module(f"compumedics.{name}.cli")
        except ImportError:
            continue
        mod.register(sub)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
