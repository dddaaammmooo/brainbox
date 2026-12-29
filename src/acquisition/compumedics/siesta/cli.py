"""``compumedics siesta ...`` commands."""

import csv
import datetime as _dt
import ipaddress
import select
import socket
import sys
import time

from .constants import REGISTER_PORT


def register(subparsers) -> None:
    """Add the ``siesta`` commands to the command line parser."""
    p = subparsers.add_parser("siesta", help="Siesta / SynAmps Wireless (802.11 UDP)")
    p.add_argument("--register-port", type=int, default=REGISTER_PORT, help="device rego port (default 5709)")
    p.add_argument("--bind", default="", help="local address for the host sockets")
    p.add_argument("--timeout", type=float, default=5.0)
    sub = p.add_subparsers(dest="action", required=True)

    def target(sp):
        """Add the arguments that select one device."""
        sp.add_argument("host", help="device IP address or host name")
        sp.add_argument("serial", type=int, help="device serial number ")

    s = sub.add_parser("scan", help="probe addresses with a rego packet (needs the serial)")
    s.add_argument("network", help="IP, CIDR range (e.g. 192.168.1.0/24) or comma list")
    s.add_argument("serial", type=int)
    s.add_argument("-w", "--wait", type=float, default=1.5)
    s.set_defaults(func=_scan)

    s = sub.add_parser("status", help="global status, disk info and device time")
    target(s)
    s.set_defaults(func=_status)

    s = sub.add_parser("montage", help="read and print the device montage")
    target(s)
    s.add_argument("--raw", action="store_true", help="also print every record")
    s.set_defaults(func=_montage)

    s = sub.add_parser("time", help="show or set the device clock")
    target(s)
    s.add_argument("--set", nargs="?", const="now", help="'now' or 'YYYY-MM-DD HH:MM:SS'")
    s.set_defaults(func=_time)

    s = sub.add_parser("stream", help="stream samples and write CSV (one row per frame sample of the fastest channel)")
    target(s)
    s.add_argument("-d", "--duration", type=float, default=10.0)
    s.add_argument("-c", "--channels", default="all", help="comma-separated labels or input numbers")
    s.add_argument("-o", "--output", help="CSV file (default stdout)")
    s.add_argument("--raw", action="store_true", help="write raw counts instead of converted values")
    s.add_argument("--ambulatory", action="store_true", help="also start on-board recording ('SR' 0x18)")
    s.set_defaults(func=_stream)

    s = sub.add_parser("config", help="change device settings")
    target(s)
    s.add_argument("--name", help="device name (MF function 1 with a device-info record)")
    s.add_argument("--ambulatory", choices=("on", "off"), help="switch on-board recording")
    s.add_argument("--cal-signal", choices=("on", "off"))
    s.add_argument("--impedance", type=lambda x: int(x, 0), metavar="MASK", help="enter impedance mode for MASK")
    s.set_defaults(func=_config)

    def ir(sp):
        """Add the arguments of the infrared link."""
        sp.add_argument("--port", required=True, help="serial port of the IR dongle, e.g. /dev/ttyUSB0 or COM1")
        sp.add_argument("--baud-index", type=int, default=3, choices=(0, 1, 3),
                        help="0=9600 1=19200 3=115200 (default)")

    s = sub.add_parser("ir-info", help="read device info/settings over the IR link (needs pyserial)")
    ir(s)
    s.set_defaults(func=_ir_info)

    s = sub.add_parser("ir-set-ip", help="set Siesta 802 IP, destination (host) IP and gateway over IR")
    ir(s)
    s.add_argument("ip")
    s.add_argument("destination", help="IP of the PC that receives the data")
    s.add_argument("gateway", nargs="?", default="0.0.0.0")
    s.set_defaults(func=_ir_set_ip)

    s = sub.add_parser("ir-set-time", help="set the device clock over IR (seconds forced to 0)")
    ir(s)
    s.set_defaults(func=_ir_set_time)

    s = sub.add_parser("ir-set-options", help="set option flags over IR")
    ir(s)
    s.add_argument("--auto-start", choices=("on", "off"))
    s.add_argument("--disable-off-switch", choices=("on", "off"))
    s.add_argument("--charger", choices=("on", "off"))
    s.set_defaults(func=_ir_set_options)

    s = sub.add_parser("ir-set-wlan", help="set 802.11b options over IR")
    ir(s)
    s.add_argument("--ssid")
    s.add_argument("--channel", type=int)
    s.add_argument("--adhoc", choices=("on", "off"))
    s.add_argument("--wep-key", help="hex key, 10 digits (40-bit) or 26 digits (128-bit); '' disables WEP")
    s.add_argument("--open-auth", choices=("on", "off"))
    s.add_argument("--power-save", type=int, choices=range(6))
    s.add_argument("--tx-power", type=int, choices=range(5))
    s.set_defaults(func=_ir_set_wlan)

    s = sub.add_parser("simulate", help="run a software Siesta on this machine")
    s.add_argument("--serial", type=int, default=1234)
    s.add_argument("--host", default="127.0.0.1", help="address to bind")
    s.add_argument("--control-port", type=int, default=0)
    s.set_defaults(func=_simulate)


def _device(a, read_montage=True):
    """Connect to the device chosen on the command line."""
    from .device import SiestaDevice
    dev = SiestaDevice(a.host, a.serial, a.register_port, a.bind, a.timeout)
    return dev.connect(read_montage=read_montage)


def _hosts(spec):
    """Yield the addresses in a list of hosts and networks."""
    for part in spec.split(","):
        if "/" in part:
            yield from (str(h) for h in ipaddress.ip_network(part, strict=False).hosts())
        else:
            yield part


def _scan(a):
    """Ask a range of addresses for a device."""
    from . import packets as P
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((a.bind, 0))
    port = s.getsockname()[1]
    rego = P.build_rego(a.serial, port, port, port)
    for h in _hosts(a.network):
        try:
            s.sendto(rego, (h, a.register_port))
        except OSError:
            pass
    found = 0
    end = time.monotonic() + a.wait
    while time.monotonic() < end:
        r, _, _ = select.select([s], [], [], end - time.monotonic())
        if not r:
            break
        data, src = s.recvfrom(64)
        try:
            ctl = P.parse_rego_reply(data)
        except P.ProtocolError:
            continue
        found += 1
        print(f"{src[0]:15}  serial={a.serial}  control port={ctl}")
    s.close()
    if not found:
        print("No Siesta answered. The device only answers a rego carrying its own serial.", file=sys.stderr)
        return 1


def _status(a):
    """Print the status of a device."""
    dev = _device(a, read_montage=False)
    try:
        st, di = dev.status, dev.disk
        try:
            when = dev.device_time()
        except Exception:
            when = None
        print(f"Serial:        {dev.serial}\nControl port:  {dev.link.control_port}\n"
              f"Streaming:     {'yes' if st.streaming else 'no'}\n"
              f"Ambulatory:    {'recording' if st.ambulatory_recording else 'off'}\n"
              f"Study exists:  {'yes' if st.study_exists else 'no'}\n"
              f"Flash card:    {'inserted' if di.flash_inserted else 'none'}\n"
              f"Battery:       {st.battery_volts:.1f} V (raw {st.battery_raw})\n"
              f"Temperature:   {st.temperature_c:.0f} C\n"
              f"Status flags:  0x{st.status_flags:04X}   config flags: 0x{st.config_flags:04X}\n"
              f"Device clock:  {when or 'unavailable'}")
    finally:
        dev.close()


def _montage(a):
    """Print the channels of a device."""
    dev = _device(a)
    try:
        m = dev.montage
        di = m.device_info
        print(f"Device name: {di.name if di else '?'}   {len(m.channels)} channels, "
              f"{m.words_per_frame} sample words per frame")
        print(f"{'input':>5} {'slot':>4} {'label':12} {'rate':>5} {'group':>5} {'cal':>5} {'units/count':>12}")
        for ch in m.channels:
            cal = f"{ch.info.cal_id}" if ch.info.cal_id != 0xFFFF else "-"
            print(f"{ch.input:5d} {ch.slot:4d} {ch.label:12} {ch.rate:5d} {ch.info.group_id:5d} {cal:>5} {ch.scale:12.4g}")
        if a.raw:
            for r in m.records:
                print(r)
    finally:
        dev.close()


def _time(a):
    """Show or set the clock of a device."""
    dev = _device(a, read_montage=False)
    try:
        if a.set:
            when = _dt.datetime.now() if a.set == "now" else _dt.datetime.strptime(a.set, "%Y-%m-%d %H:%M:%S")
            dev.set_device_time(when)
        print(dev.device_time())
    finally:
        dev.close()


def _stream(a):
    """Write samples as CSV."""
    dev = _device(a)
    out = open(a.output, "w", newline="") if a.output else sys.stdout
    try:
        chans = dev.montage.channels
        if a.channels != "all":
            want = a.channels.split(",")
            chans = [ch for ch in chans if ch.label in want or str(ch.input) in want]
        chans = [ch for ch in chans if ch.rate > 0]
        w = csv.writer(out)
        w.writerow(["frame", "index"] + [ch.label or str(ch.input) for ch in chans])
        top = max(ch.rate for ch in chans)
        for fr in dev.stream(duration=a.duration, ambulatory=True if a.ambulatory else None):
            cols = [fr.raw[ch.input] if a.raw else fr.values(ch.input) for ch in chans]
            for k in range(top):
                row = []
                for ch, col in zip(chans, cols):
                    v = col[k * ch.rate // top]                 # sample-and-hold slower channels
                    row.append(v if a.raw else f"{v:.7g}")
                w.writerow([fr.counter, k] + row)
    finally:
        dev.close()
        if out is not sys.stdout:
            out.close()


def _config(a):
    """Change the settings of a device."""
    from .constants import DataRecordFlags
    dev = _device(a, read_montage=False)
    try:
        if a.name:
            dev.set_device_name(a.name)
        if a.ambulatory:
            radio = DataRecordFlags.RADIO if dev.status.streaming else 0
            amb = DataRecordFlags.AMBULATORY if a.ambulatory == "on" else 0
            st = dev.set_data_record(radio | amb)
            print(f"ambulatory recording: {'on' if st.ambulatory_recording else 'off'}")
        if a.cal_signal:
            dev.calibration_signal(a.cal_signal == "on")
        if a.impedance is not None:
            print(f"impedance mask echoed: 0x{dev.impedance_mode(a.impedance):08X}")
    finally:
        dev.streaming = False
        dev.close()


def _simulate(a):
    """Run a simulated device until interrupted."""
    from .simulator import SiestaSimulator
    with SiestaSimulator(a.serial, a.host, a.register_port, a.control_port) as sim:
        print(f"Simulated Siesta serial={a.serial} on {a.host} (rego UDP {sim.register_port}, "
              f"control UDP {sim.control_port}); Ctrl-C to stop")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass


def _ir_link(a):
    """Open the infrared link and wait for a device."""
    from .ircfg import IrLink, SerialPort
    link = IrLink(SerialPort(a.port, a.baud_index))
    b = link.wait_beacon()
    print(f"{b.model_name} serial {b.serial}  hw 0x{b.hardware:04X}  fw {b.firmware_str}  '{b.name}'")
    return link


def _ir_info(a):
    """Print all settings read through infrared."""
    link = _ir_link(a)
    try:
        b = link.beacon
        if b.firmware >= 0x200:
            print(f"Version:     {link.version()}")
        if b.firmware > 0x310:
            print(f"MAC:         {link.mac()}")
        print(f"Options:     {link.options()!r}")
        print(f"Clock:       {link.device_time()}")
        if b.is_802:
            ipc = link.ip_config()
            print(f"IP:          {ipc.ip}  destination {ipc.destination}  gateway {ipc.gateway}")
            w = link.wlan()
            print(f"WLAN:        ssid '{w.ssid}' channel {w.channel} flags 0x{w.flags:X} "
                  f"power-save {w.power_save} tx-power {w.tx_power} key {w.key_hex or '-'}")
    finally:
        link.close()


def _ir_set_ip(a):
    """Set the network addresses through infrared."""
    from .ircfg import IpConfig
    link = _ir_link(a)
    try:
        got = link.set_ip_config(IpConfig(a.ip, a.destination, a.gateway))
        print(f"IP {got.ip} destination {got.destination} gateway {got.gateway}")
    finally:
        link.close()


def _ir_set_time(a):
    """Set the clock through infrared."""
    link = _ir_link(a)
    try:
        print(link.set_device_time())
    finally:
        link.close()


def _ir_set_options(a):
    """Set the option flags through infrared."""
    from .ircfg import OptionFlags
    link = _ir_link(a)
    try:
        f = link.options()
        for arg, bit in ((a.auto_start, OptionFlags.AUTO_START_FLASH_RECORDING),
                         (a.disable_off_switch, OptionFlags.DISABLE_OFF_SWITCH),
                         (a.charger, OptionFlags.ENABLE_BATTERY_CHARGER)):
            if arg:
                f = (f | bit) if arg == "on" else (f & ~bit)
        print(repr(link.set_options(f)))
    finally:
        link.close()


def _ir_set_wlan(a):
    """Set the wireless network through infrared."""
    from .ircfg import WlanFlags, pack_wep_key
    link = _ir_link(a)
    try:
        w = link.wlan()
        if a.ssid is not None:
            w.ssid = a.ssid
        if a.channel is not None:
            w.channel = a.channel
        if a.power_save is not None:
            w.power_save = a.power_save
        if a.tx_power is not None:
            w.tx_power = a.tx_power
        for arg, bit in ((a.adhoc, WlanFlags.AD_HOC), (a.open_auth, WlanFlags.OPEN_AUTH)):
            if arg:
                w.flags = (w.flags | bit) if arg == "on" else (w.flags & ~bit)
        if a.wep_key is not None:
            w.flags &= ~(WlanFlags.WEP | WlanFlags.KEY_128)
            w.key_words = (0,) * 7
            if a.wep_key:
                if len(a.wep_key) not in (10, 26):
                    raise SystemExit("WEP key must be 10 or 26 hex digits")
                w.key_words = pack_wep_key(a.wep_key)
                w.flags |= WlanFlags.WEP | (WlanFlags.KEY_128 if len(a.wep_key) == 26 else 0)
        got = link.set_wlan(w)
        print(f"ssid '{got.ssid}' channel {got.channel} flags 0x{got.flags:X}")
    finally:
        link.close()
