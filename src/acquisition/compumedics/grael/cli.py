"""``compumedics grael ...`` commands."""

import csv
import sys
import time

from .constants import BEACON_PORT, CHANNELS, CHANNELS_BY_NAME, CONTROL_PORT, STREAM_PORT


def register(subparsers) -> None:
    """Add the ``grael`` commands to the command line parser."""
    p = subparsers.add_parser("grael", help="Grael PSG / EEG (Ethernet)")
    p.add_argument("--control-port", type=int, default=CONTROL_PORT)
    p.add_argument("--stream-port", type=int, default=STREAM_PORT)
    p.add_argument("--beacon-port", type=int, default=BEACON_PORT)
    p.add_argument("--broadcast", default="255.255.255.255", help="broadcast address for IpAd")
    sub = p.add_subparsers(dest="action", required=True)

    s = sub.add_parser("scan", help="listen for discovery beacons")
    s.add_argument("-t", "--timeout", type=float, default=10.0)
    s.set_defaults(func=_scan)

    def target(sp):
        """Add the arguments that select one device."""
        sp.add_argument("address", help="device IP (from 'scan')")
        sp.add_argument("device_id", type=lambda x: int(x, 0), help="device id, e.g. 0x00123456")

    s = sub.add_parser("status", help="query status ('DSts')")
    target(s)
    s.set_defaults(func=_status)

    s = sub.add_parser("ip", help="show or change IP settings (broadcast 'IpAd')")
    target(s)
    g = s.add_mutually_exclusive_group()
    g.add_argument("--set", nargs="+", metavar=("IP", "MASK"), help="IP MASK [GATEWAY]")
    g.add_argument("--dhcp", action="store_true")
    s.set_defaults(func=_ip)

    s = sub.add_parser("name", help="rename the device ('Name')")
    target(s)
    s.add_argument("name")
    s.set_defaults(func=_name)

    s = sub.add_parser("stream", help="acquire samples and print CSV")
    target(s)
    s.add_argument("-r", "--rate", type=int, default=256, choices=(256, 512, 1024, 2048))
    s.add_argument("-d", "--duration", type=float, default=10.0)
    s.add_argument("-c", "--channels", default="Fp1,Fp2,C3,C4,ECG,Thor,Abdo,SpO2,Pulse",
                   help="comma-separated channel names or 'all'")
    s.add_argument("-o", "--output", help="CSV file (default stdout)")
    s.set_defaults(func=_stream)

    s = sub.add_parser("simulate", help="run a software Grael on this machine")
    s.add_argument("--bind", default="127.0.0.1")
    s.add_argument("--beacon-to", default="127.0.0.1", help="beacon destination address")
    s.add_argument("--id", type=lambda x: int(x, 0), default=0x00C0FFEE)
    s.add_argument("--name", default="Sim Grael")
    s.set_defaults(func=_simulate)


def _device(a):
    """Return the device chosen on the command line."""
    from .device import GraelDevice
    return GraelDevice(a.address, a.device_id, a.control_port, a.stream_port, a.broadcast)


def _scan(a):
    """List the devices whose beacons are heard."""
    from .discovery import scan
    found = scan(a.timeout, a.beacon_port)
    if not found:
        print("No Grael beacons heard. Check the device is on and on this subnet.", file=sys.stderr)
        return 1
    for b in found:
        print(f"{b.address:15}  id=0x{b.device_id:08X}  {b.model_name:13}  hw=0x{b.hardware_version:08X}  '{b.name}'")


def _status(a):
    """Print the status of a device."""
    with _device(a) as dev:
        st = dev.status()
    print(f"Name:        {st.name}\nHardware:    v{st.hardware_version[0]}.{st.hardware_version[1]:02d}\n"
          f"Firmware:    v{st.firmware_version[0]}.{st.firmware_version[1]:02d} build {st.firmware_build}\n"
          f"MAC:         {st.mac}\nIP:          {st.ip} / {st.netmask} gw {st.gateway}"
          f" ({'DHCP' if st.dhcp else 'static'})\nMode:        {st.mode}"
          f"{' -> ' + st.stream_destination if st.stream_destination else ''}\n"
          f"Oximeter:    {'present' if st.oximeter_present else 'absent'}\n"
          f"Calibration: {'BAD' if st.calibration_bad else 'ok'}")


def _ip(a):
    """Show or change the network settings."""
    with _device(a) as dev:
        if a.dhcp:
            cfg = dev.use_dhcp()
        elif a.set:
            cfg = dev.set_ip_config(*a.set[:3])
        else:
            cfg = dev.get_ip_config()
    print("IP {} mask {} gateway {}".format(*cfg))


def _name(a):
    """Rename a device."""
    with _device(a) as dev:
        dev.set_name(a.name)
    print(f"Renamed to '{a.name}'")


def _stream(a):
    """Write samples as CSV."""
    ids = range(len(CHANNELS)) if a.channels == "all" else [CHANNELS_BY_NAME[n].id for n in a.channels.split(",")]
    out = open(a.output, "w", newline="") if a.output else sys.stdout
    w = csv.writer(out)
    w.writerow(["seq"] + [CHANNELS[i].name for i in ids])
    with _device(a) as dev:
        for fr in dev.stream(a.rate, a.duration):
            w.writerow([fr.seq] + [f"{fr.value(i):.7g}" for i in ids])
    if out is not sys.stdout:
        out.close()


def _simulate(a):
    """Run a simulated device until interrupted."""
    from .simulator import GraelSimulator
    sim = GraelSimulator(a.id, a.name, a.bind, a.control_port, a.stream_port, (a.beacon_to, a.beacon_port))
    with sim:
        print(f"Simulated Grael id=0x{a.id:08X} on {a.bind} (UDP {a.control_port}, TCP {a.stream_port}); Ctrl-C to stop")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
