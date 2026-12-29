"""``compumedics nuamps ...`` commands."""

import csv
import functools
import sys

from .constants import NUM_CHANNELS


def _guard(func):
    """Turn a missing pyusb or absent amplifier into a one-line error."""
    @functools.wraps(func)
    def run(a):
        """Run the command and turn expected errors into a message."""
        try:
            return func(a)
        except (ImportError, LookupError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    return run


def register(subparsers) -> None:
    """Add the ``nuamps`` commands to the command line parser."""
    p = subparsers.add_parser("nuamps", help="NuAmps / ScanLT (USB)")
    p.add_argument("--index", type=int, default=0, help="which amplifier if several are attached")
    p.add_argument("--simulate", action="store_true", help="use the built-in software amplifier")
    sub = p.add_subparsers(dest="action", required=True)

    s = sub.add_parser("list", help="list attached amplifiers (VID 0B6E PID 1B8B)")
    s.set_defaults(func=_guard(_list))

    s = sub.add_parser("info", help="read model, serial, firmware and calibration")
    s.add_argument("--calibration", action="store_true", help="also print per-channel calibration")
    s.set_defaults(func=_guard(_info))

    s = sub.add_parser("stream", help="acquire samples and print CSV (uV)")
    s.add_argument("-d", "--duration", type=float, default=10.0, help="seconds (1000 samples/s)")
    s.add_argument("-c", "--channels", default="all", help="comma-separated electrode numbers 1-40 or 'all'")
    s.add_argument("--no-trigger", action="store_true", help="disable the trigger channel")
    s.add_argument("-o", "--output", help="CSV file (default stdout)")
    s.set_defaults(func=_guard(_stream))

    s = sub.add_parser("impedance", help="run the 30 Hz impedance test and print kOhm per electrode")
    s.add_argument("-t", "--seconds", type=float, default=2.0)
    s.set_defaults(func=_guard(_impedance))

    s = sub.add_parser("lcd", help="write text to the headbox display")
    s.add_argument("text")
    s.set_defaults(func=_guard(_lcd))


def _transport(a):
    """Return the USB or simulated connection chosen on the command line."""
    if a.simulate:
        from .simulator import NuAmpsSimulator
        return NuAmpsSimulator()
    from .transport import PyUsbTransport
    return PyUsbTransport(index=a.index)


def _device(a):
    """Open the device chosen on the command line."""
    from .device import NuAmpsDevice
    sleep = (lambda s: None) if a.simulate else None
    dev = NuAmpsDevice(_transport(a), **({"sleep": sleep} if sleep else {}))
    dev.open()
    return dev


def _list(a):
    """List the connected amplifiers."""
    if a.simulate:
        print("simulated NuAmps")
        return 0
    from .transport import list_devices
    found = list_devices()
    if not found:
        print("No NuAmps found (VID 0B6E PID 1B8B). On Linux check udev permissions.", file=sys.stderr)
        return 1
    for i, d in enumerate(found):
        print(f"[{i}] {d}")


def _info(a):
    """Print what the amplifier says about itself."""
    with _device(a) as dev:
        info = dev.info
        print(info.describe())
        if a.calibration:
            cal = info.calibration
            for ch, (o, r, g) in enumerate(zip(cal.offsets, cal.references, cal.gains)):
                print(f"wire {ch:2d}: offset {o:7d}  reference {r:9d}  gain {g:.6f}")


def _stream(a):
    """Write samples as CSV."""
    chans = list(range(NUM_CHANNELS)) if a.channels == "all" else [int(c) - 1 for c in a.channels.split(",")]
    out = open(a.output, "w", newline="") if a.output else sys.stdout
    w = csv.writer(out)
    w.writerow(["index"] + [f"E{c + 1}" for c in chans] + ["trigger"])
    try:
        with _device(a) as dev:
            for s in dev.stream(a.duration, trigger=not a.no_trigger):
                uv = s.microvolts
                w.writerow([s.index] + ["" if uv[c] is None else f"{uv[c]:.3f}" for c in chans] + [s.trigger])
    finally:
        if out is not sys.stdout:
            out.close()


def _impedance(a):
    """Print the impedance of each electrode."""
    with _device(a) as dev:
        ohms = dev.impedance(a.seconds)
    for ch, r in enumerate(ohms):
        print(f"E{ch + 1:<3d} {r / 1000.0:8.1f} kOhm")


def _lcd(a):
    """Show a text on the display of the amplifier."""
    with _device(a) as dev:
        dev.set_lcd_text(a.text)
