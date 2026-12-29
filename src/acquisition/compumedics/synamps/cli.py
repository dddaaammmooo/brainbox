"""``compumedics synamps ...`` commands."""

import csv
import sys

from .constants import SAMPLE_RATES, SLOTS_PER_HEADBOX, ImpedanceMode, slot_name


def register(subparsers) -> None:
    """Add the ``synamps`` commands to the command line parser."""
    p = subparsers.add_parser("synamps", help="SynAmps2 / SynAmps RT (USB 2.0)")
    p.add_argument("--backend", choices=("auto", "win", "usb", "sim"), default="auto",
                   help="win = vendor USB driver (Windows), usb = pyusb, sim = built-in simulator")
    p.add_argument("--vid", type=lambda x: int(x, 16), help="USB vendor id (hex) for --backend usb")
    p.add_argument("--pid", type=lambda x: int(x, 16), help="USB product id (hex) for --backend usb")
    p.add_argument("--headboxes", type=int, default=1, help="number of simulated headboxes (--backend sim)")
    p.add_argument("--force-rt", action="store_true", help="use the RT impedance formula ('ForceRT')")
    sub = p.add_subparsers(dest="action", required=True)

    s = sub.add_parser("list", help="list amplifiers the selected backend can see")
    s.set_defaults(func=_list)

    s = sub.add_parser("firmware-info", help="show the firmware images inside a Syn2ldr.sys (offline)")
    s.add_argument("--driver", required=True, help="path to the vendor firmware-loader file Syn2ldr.sys")
    s.set_defaults(func=_firmware_info)

    s = sub.add_parser("load-firmware", help="download FX2 firmware into 0B6E:0005 headboxes (pyusb)")
    s.add_argument("--driver", required=True, help="path to the vendor firmware-loader file Syn2ldr.sys")
    s.add_argument("--wait", type=float, default=10.0, help="seconds to wait for re-enumeration")
    s.set_defaults(func=_load_firmware)

    s = sub.add_parser("info", help="port numbers, part/serial numbers, gains")
    s.set_defaults(func=_info)

    s = sub.add_parser("eeprom", help="dump the raw 0x52E-byte EEPROM image of one headbox")
    s.add_argument("headbox", type=int, nargs="?", default=1, help="1-based headbox number")
    s.add_argument("-o", "--output", required=True, help="output file")
    s.set_defaults(func=_eeprom)

    s = sub.add_parser("stream", help="acquire and print CSV (uV)")
    s.add_argument("-r", "--rate", type=int, default=1000, choices=SAMPLE_RATES)
    s.add_argument("-d", "--duration", type=float, default=10.0)
    s.add_argument("-c", "--channels", default="1-8",
                   help="global channel ids (headbox*70+slot, 0-based), ranges allowed, or 'all'")
    s.add_argument("--ac", action="store_true", help="AC mode (high-gain calibration set)")
    s.add_argument("-o", "--output", help="CSV file (default stdout)")
    s.set_defaults(func=_stream)

    s = sub.add_parser("impedance", help="measure electrode impedances (kOhm)")
    s.add_argument("--mode", choices=[m.name.lower() for m in ImpedanceMode], default="all")
    s.add_argument("-c", "--channels", default="all")
    s.set_defaults(func=_impedance)


def _channels(spec: str, headboxes: int):
    """Parse a list of channels and ranges."""
    if spec == "all":
        return None
    out = []
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += range(int(a), int(b) + 1)
        else:
            out.append(int(part))
    return out


def _device(a):
    """Open the device chosen on the command line."""
    from .device import SynAmpsDevice
    if a.backend == "sim":
        return SynAmpsDevice.simulated(a.headboxes, force_rt=a.force_rt, realtime=True)
    return SynAmpsDevice.open(a.backend, a.vid, a.pid, force_rt=a.force_rt)


def _list(a):
    """List the connected headboxes."""
    if a.backend == "sim":
        print(f"{a.headboxes} simulated headbox(es)")
        return 0
    if a.backend == "win" or (a.backend == "auto" and sys.platform == "win32"):
        from .transport import WinIoctlTransport
        from .constants import DEVICE_PATH_FMT
        slots = WinIoctlTransport.probe()
        for s in slots:
            print(DEVICE_PATH_FMT.format(s))
    else:
        from .transport import find_usb_devices
        slots = find_usb_devices(a.vid, a.pid)
        for d in slots:
            print(d)
    if not slots:
        print("No SynAmps found.", file=sys.stderr)
        return 1
    return 0


def _firmware_info(a):
    """Describe the firmware inside a driver file."""
    from .firmware import load_driver_file
    fw = load_driver_file(a.driver)
    d = fw.descriptors
    print(f"Installer filter removed: {'yes' if fw.inno_filtered else 'no'}")
    print(f"loader: {len(fw.loader)} records at 0x{fw.loader_offset:X}")
    print(f"main:   {len(fw.main)} records at 0x{fw.main_offset:X}, device {d.vendor_id:04x}:{d.product_id:04x}"
          f" USB {d.bcd_usb >> 8}.{(d.bcd_usb >> 4) & 0xF}")
    for i, cfg in enumerate(d.configurations):
        for j, eps in enumerate(cfg):
            desc = ", ".join(f"0x{e.address:02x} {'IN' if e.is_in else 'OUT'} {e.max_packet}" for e in eps) or "none"
            print(f"config {i} interface {j}: {desc}")
    print("strings: " + "; ".join(d.strings))


def _load_firmware(a):
    """Load the firmware into the headboxes that need it."""
    from .firmware import load_driver_file, load_usb
    n = load_usb(load_driver_file(a.driver), wait_s=a.wait)
    print(f"programmed {n} headbox(es)")
    return 0 if n else 1


def _info(a):
    """Print what the headboxes say about themselves."""
    with _device(a) as dev:
        for line in dev.info():
            print(line)


def _eeprom(a):
    """Save the EEPROM of a headbox to a file."""
    with _device(a) as dev:
        raw = dev.headboxes[a.headbox - 1].eeprom.pack()
    with open(a.output, "wb") as f:
        f.write(raw)
    print(f"wrote {len(raw)} bytes to {a.output}")


def _stream(a):
    """Write samples as CSV."""
    out = open(a.output, "w", newline="") if a.output else sys.stdout
    w = csv.writer(out)
    with _device(a) as dev:
        dev.configure(_channels(a.channels, len(dev.headboxes)), rate=a.rate, ac=a.ac)
        w.writerow(["counter", "trigger"] + [slot_name(c % SLOTS_PER_HEADBOX, c // SLOTS_PER_HEADBOX)
                                             for c in dev.channels])
        for block in dev.stream(a.duration):
            for cnt, trig, row in zip(block.counters, block.triggers, block.uv):
                w.writerow([cnt, trig] + [f"{v:.4f}" for v in row])
    if out is not sys.stdout:
        out.close()


def _impedance(a):
    """Print the impedance of each electrode."""
    with _device(a) as dev:
        dev.configure(_channels(a.channels, len(dev.headboxes)), rate=1000)
        z = dev.impedance(ImpedanceMode[a.mode.upper()], restart=False)
    for ch, kohm in z.items():
        print(f"{slot_name(ch % SLOTS_PER_HEADBOX, ch // SLOTS_PER_HEADBOX):>6}  {kohm:8.1f} kOhm")
