"""``compumedics neuvo ...`` commands."""

import csv
import sys

from .constants import (BEACON_GROUP, BEACON_PORT, CHANNELS, CHANNELS_BY_NAME, CONFIG_PORT,
                        CONTROL_PORT, DEFAULT_REVISION, OptionFlags)


def register(subparsers) -> None:
    """Add the ``neuvo`` commands to the command line parser."""
    p = subparsers.add_parser("neuvo", help="Neuvo EEG amplifier (Ethernet)")
    p.add_argument("--port", type=int, default=CONTROL_PORT, help="TCP control/data port")
    p.add_argument("--revision", type=float, default=DEFAULT_REVISION,
                   help="firmware revision of the unit (selects start command and compression)")
    p.add_argument("--group", default=BEACON_GROUP, help="multicast group (or unicast address)")
    p.add_argument("--beacon-port", type=int, default=BEACON_PORT)
    p.add_argument("--config-port", type=int, default=CONFIG_PORT)
    p.add_argument("--interface", default="0.0.0.0", help="local interface address for multicast")
    sub = p.add_subparsers(dest="action", required=True)

    s = sub.add_parser("scan", help="listen for multicast beacons")
    s.add_argument("-t", "--timeout", type=float, default=5.0)
    s.set_defaults(func=_scan)

    s = sub.add_parser("status", help="connect and print INFO / DESCRIPTIONS")
    s.add_argument("address")
    s.set_defaults(func=_status)

    s = sub.add_parser("stream", help="acquire samples and print CSV")
    s.add_argument("address")
    s.add_argument("-d", "--duration", type=float, default=5.0)
    s.add_argument("-n", "--samples", type=int, help="stop after N samples")
    s.add_argument("-r", "--rate", type=int, action="append", default=[],
                   help="channel rate(s) used to pick the master rate (ignored for compressed firmware)")
    s.add_argument("-c", "--channels", default="1,2,3,4,Trigger",
                   help="comma-separated channel names (see capabilities XML) or 'all'")
    s.add_argument("--counts", action="store_true", help="print calibrated counts instead of volts")
    s.add_argument("-o", "--output", help="CSV file (default stdout)")
    s.set_defaults(func=_stream)

    s = sub.add_parser("impedance", help="run impedance mode and print ohms per channel")
    s.add_argument("address")
    s.add_argument("--packets", type=int, default=12)
    s.add_argument("--no-leds", action="store_true")
    s.set_defaults(func=_impedance)

    s = sub.add_parser("set-ip", help="change network settings of a beaconing unit (it restarts)")
    s.add_argument("serial", type=int, help="serial number from 'scan'")
    s.add_argument("-t", "--timeout", type=float, default=5.0, help="how long to wait for its beacon")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--static", nargs="+", metavar=("IP", "MASK"), help="IP MASK [GATEWAY]")
    g.add_argument("--dhcp", action="store_true")
    s.add_argument("--name")
    s.add_argument("--new-serial", type=int)
    s.add_argument("-y", "--yes", action="store_true", help="do not ask for confirmation")
    s.set_defaults(func=_set_ip)

    s = sub.add_parser("set-options", help="change display PIN / logging options (unit restarts)")
    s.add_argument("serial", type=int)
    s.add_argument("-t", "--timeout", type=float, default=5.0)
    s.add_argument("--pin", type=int, help="enable display PIN with this number")
    s.add_argument("--display-logging", action="store_true")
    s.add_argument("--service-logging", action="store_true")
    s.add_argument("--saturation-reduction", action="store_true")
    s.add_argument("-y", "--yes", action="store_true")
    s.set_defaults(func=_set_options)

    s = sub.add_parser("simulate", help="run a software Neuvo on this machine")
    s.add_argument("--bind", default="127.0.0.1")
    s.add_argument("--amplifiers", type=int, default=1)
    s.add_argument("--raw", action="store_true", help="uncompressed DATA (firmware < 3.0)")
    s.add_argument("--beacon-to", default="127.0.0.1", help="beacon destination (group or host)")
    s.add_argument("--serial", type=int, default=31337)
    s.add_argument("--name", default="Sim Neuvo")
    s.set_defaults(func=_simulate)


def _device(a):
    """Return the device chosen on the command line."""
    from .device import NeuvoDevice
    return NeuvoDevice(a.address, a.port, a.revision)


def _scan(a):
    """List the amplifiers whose beacons are heard."""
    from .discovery import scan
    found = scan(a.timeout, a.beacon_port, a.group, a.interface)
    if not found:
        print("No Neuvo beacons heard (multicast 234.0.0.1:5813). Check the subnet / firewall.", file=sys.stderr)
        return 1
    for b in found:
        print(f"{b.address:15}  serial={b.serial:<8} {'DHCP' if b.dhcp else 'static'}  "
              f"mask={b.netmask} gw={b.gateway}  fw=0x{b.firmware:X}  '{b.name}'")


def _status(a):
    """Print what the amplifier says about itself."""
    with _device(a) as dev:
        info = dev.info
        print(f"Amplifiers:          {info.n_amplifiers}\nSamples per packet:  {info.samples_per_packet}\n"
              f"Words per packet:    {info.words_per_packet}\nVolts per bit:       "
              + ", ".join(f"{v:.6g}" for v in dev.volts_per_bit))
        for i, d in enumerate(dev.descriptions or []):
            if d.present:
                print(f"Amplifier {i + 1}: FW {d.fw_rev}  AB {d.ab_pn}/{d.ab_sn}/{d.ab_rev}  "
                      f"DB {d.db_pn}/{d.db_sn}/{d.db_rev}  LB {d.lb_pn}/{d.lb_sn}/{d.lb_rev}  "
                      f"ACGain {d.ac_gain:g}  DCGain {d.dc_gain:g}")


def _stream(a):
    """Write samples as CSV."""
    out = open(a.output, "w", newline="") if a.output else sys.stdout
    w = csv.writer(out)
    with _device(a) as dev:
        n_amp_ch = dev.info.n_amplifiers * 70
        if a.channels == "all":
            ids = [c.id for c in CHANNELS if c.is_aux or c.id < n_amp_ch]
        else:
            ids = [CHANNELS_BY_NAME[n].id for n in a.channels.split(",")]
        w.writerow(["index", "counter"] + [CHANNELS[i].name for i in ids])
        for s in dev.samples(a.duration, a.samples, a.rate):
            row = [s.index, s.counter]
            for i in ids:
                if a.counts or CHANNELS[i].is_aux:
                    row.append(s.value(i))
                else:
                    row.append(f"{s.volts(i):.7g}")
            w.writerow(row)
    if out is not sys.stdout:
        out.close()


def _impedance(a):
    """Print the impedance of each electrode."""
    with _device(a) as dev:
        z = dev.impedance(a.packets, not a.no_leds)
    for cid, ohms in sorted(z.items()):
        print(f"{CHANNELS[cid].name:>6}  {ohms / 1000.0:8.2f} kOhm")


def _find(a):
    """Wait for the beacon of the amplifier with the given serial number."""
    from .discovery import listen
    for b in listen(a.timeout, a.beacon_port, a.group, a.interface):
        if b.serial == a.serial:
            return b
    print(f"No beacon from serial {a.serial} within {a.timeout:g} s", file=sys.stderr)
    return None


def _confirm(a) -> bool:
    """Ask before changing the configuration of the amplifier."""
    if a.yes:
        return True
    return input("This will change the configuration and the Neuvo will restart. Continue? [y/N] ").lower() == "y"


def _set_ip(a):
    """Change the network settings."""
    from .discovery import set_network
    b = _find(a)
    if b is None or not _confirm(a):
        return 1
    if a.dhcp:
        set_network(b, dhcp=True, name=a.name, new_serial=a.new_serial, group=a.group,
                    port=a.config_port, interface=a.interface)
    else:
        ip, mask = a.static[0], a.static[1] if len(a.static) > 1 else "255.255.255.0"
        gw = a.static[2] if len(a.static) > 2 else "0.0.0.0"
        set_network(b, ip, mask, gw, dhcp=False, name=a.name, new_serial=a.new_serial,
                    group=a.group, port=a.config_port, interface=a.interface)
    print("Request sent.")


def _set_options(a):
    """Change the access code and the logging options."""
    from .discovery import set_options
    b = _find(a)
    if b is None or not _confirm(a):
        return 1
    flags = 0
    if a.pin is not None:
        flags |= OptionFlags.PIN_ENABLED
    if a.display_logging:
        flags |= OptionFlags.DISPLAY_LOGGING
    if a.service_logging:
        flags |= OptionFlags.SERVICE_LOGGING
    if a.saturation_reduction:
        flags |= OptionFlags.SATURATION_REDUCTION
    set_options(b, flags, a.pin or 0, a.group, a.config_port, a.interface)
    print("Request sent.")


def _simulate(a):
    """Run a simulated amplifier until interrupted."""
    from .simulator import NeuvoSimulator, run_forever
    sim = NeuvoSimulator(a.bind, a.port, a.amplifiers, compressed=not a.raw, serial=a.serial, name=a.name,
                         beacon_target=(a.beacon_to, a.beacon_port), config_port=a.config_port)
    print(f"Simulated Neuvo serial {a.serial} on {a.bind}:{a.port} "
          f"({'raw' if a.raw else 'compressed'}; beacons -> {a.beacon_to}:{a.beacon_port}); Ctrl-C to stop")
    run_forever(sim)
