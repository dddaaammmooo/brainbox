"""``compumedics eseries ...`` commands."""

import csv
import sys
import time

from .constants import ANNOUNCE_GROUP, CHANNELS, CHANNELS_BY_NAME, COMMAND_GROUP, PORT


def register(subparsers) -> None:
    """Add the ``eseries`` commands to the command line parser."""
    p = subparsers.add_parser("eseries", help="E-Series EEG/PSG (Ethernet multicast)")
    p.add_argument("--interface", default="0.0.0.0", help="local IPv4 address to use for multicast")
    p.add_argument("--announce", default=f"{ANNOUNCE_GROUP}:{PORT}", help="announcement group:port")
    p.add_argument("--command", default=f"{COMMAND_GROUP}:{PORT}", help="command group:port")
    p.add_argument("--data", default=None, help="sample group:port (default 234.6.<hi>.<lo>:3456)")
    sub = p.add_subparsers(dest="action", required=True)

    s = sub.add_parser("scan", help="listen for announcements")
    s.add_argument("-t", "--timeout", type=float, default=10.0)
    s.set_defaults(func=_scan)

    def target(sp):
        """Add the arguments that select one device."""
        sp.add_argument("device_id", type=int, help="device number (as in 'E-Series (n)')")
        sp.add_argument("--no-wait", action="store_true",
                        help="do not wait for the announcement before sending START")
        sp.add_argument("--timeout", type=float, default=30.0, help="announcement wait (s)")

    s = sub.add_parser("stream", help="acquire samples and print CSV")
    target(s)
    s.add_argument("-d", "--duration", type=float, default=10.0)
    s.add_argument("-c", "--channels", default="Channel 1:256:0.004,Channel 2:256:0.004,SpO2:16,Pulse:16",
                   help="comma list of NAME|ID[:RATE[:RANGE]]")
    s.add_argument("-o", "--output", help="CSV file (default stdout)")
    s.set_defaults(func=_stream)

    s = sub.add_parser("impedance", help="measure electrode impedance (channels 1-32)")
    target(s)
    s.add_argument("--threshold", type=float, help="light LEDs of electrodes above this (ohm)")
    s.set_defaults(func=_impedance)

    s = sub.add_parser("cal", help="switch the calibration signal on/off")
    target(s)
    s.add_argument("state", choices=("on", "off"))
    s.set_defaults(func=_cal)

    s = sub.add_parser("photic", help="photic stimulator frequency (0 = off)")
    target(s)
    s.add_argument("hz", type=int)
    s.set_defaults(func=_photic)

    s = sub.add_parser("simulate", help="run a software E-Series on this machine")
    s.add_argument("--id", type=int, default=7)
    s.set_defaults(func=_simulate)


def _addr(text):
    """Parse ``host:port``."""
    host, _, port = text.rpartition(":")
    return (host, int(port))


def _endpoints(a):
    """Return the multicast addresses chosen on the command line."""
    from .transport import Endpoints
    return Endpoints(_addr(a.announce), _addr(a.command), _addr(a.data) if a.data else None,
                     a.interface)


def _parse_channels(text):
    """Parse a list such as ``1:256,SpO2`` into a configuration for each channel."""
    from .stream import ChannelConfig
    cfg = {}
    for item in text.split(","):
        parts = item.split(":")
        ch = CHANNELS[int(parts[0])] if parts[0].isdigit() else CHANNELS_BY_NAME[parts[0]]
        rate = int(parts[1]) if len(parts) > 1 else max(ch.rates)
        span = float(parts[2]) if len(parts) > 2 else None
        cfg[ch.id] = ChannelConfig(rate, span)
    return cfg


def _device(a):
    """Connect to the device chosen on the command line."""
    from .device import ESeriesDevice
    dev = ESeriesDevice(a.device_id, _endpoints(a))
    dev.connect(a.timeout, wait_announcement=not a.no_wait)
    return dev


def _scan(a):
    """List the devices that announce themselves."""
    from .discovery import scan
    found = scan(a.timeout, _endpoints(a))
    if not found:
        print("No E-Series announcements heard (is multicast reaching this interface?).",
              file=sys.stderr)
        return 1
    for d in found:
        print(f"E-Series ({d.device_id})  from {d.address}  payload={d.payload.hex()}")


def _stream(a):
    """Write samples as CSV."""
    cfg = _parse_channels(a.channels)
    ids = sorted(cfg)
    out = open(a.output, "w", newline="") if a.output else sys.stdout
    w = csv.writer(out)
    w.writerow(["channel", "index", "value", "unit"])
    counts = {ch: 0 for ch in ids}
    with _device(a) as dev:
        dev.configure(cfg)
        for tick in dev.stream(a.duration):
            for ch, vals in tick.items():
                for v in vals:
                    w.writerow([CHANNELS[ch].name, counts[ch], f"{v:.7g}", CHANNELS[ch].unit])
                    counts[ch] += 1
        print(f"stats: {dev.stats}", file=sys.stderr)
    if out is not sys.stdout:
        out.close()


def _impedance(a):
    """Print the impedance of each electrode."""
    with _device(a) as dev:
        z = dev.measure_impedance(a.threshold, leave_on=a.threshold is not None)
        if a.threshold is not None:
            dev.impedance_mode(False)
    for ch, v in enumerate(z[:32]):
        print(f"{CHANNELS[ch].name:12} {'off' if v < 0 else f'{v / 1000:.1f} kOhm'}")


def _cal(a):
    """Switch the calibration signal."""
    with _device(a) as dev:
        dev.calibration_signal(a.state == "on")
        dev.cal_on = False          # leave it as requested on exit


def _photic(a):
    """Set the flash rate of the photic stimulator."""
    with _device(a) as dev:
        dev.photic(a.hz)


def _simulate(a):
    """Run a simulated device until interrupted."""
    from .simulator import ESeriesSimulator
    with ESeriesSimulator(a.id, _endpoints(a)) as sim:
        print(f"Simulated E-Series ({a.id}) announcing on {sim.endpoints.announce}, data to "
              f"{sim.endpoints.data_for(a.id)}; Ctrl-C to stop")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
