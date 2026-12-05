"""Universal, vendor-agnostic Brainbox command-line interface.

Works uniformly across every hardware driver registered in :mod:`acquisition`
(physical amplifiers, simulators, LSL, BrainFlow, or third-party entry-point
plugins) with zero vendor-specific coupling.

Subcommands:
  * ``brainbox drivers`` — List all registered ``{vendor}/{device}`` drivers.
  * ``brainbox info`` — Connect (or inspect) a driver and display its channel capabilities.
  * ``brainbox impedance`` — Run an electrode impedance check on any impedance-capable device.
  * ``brainbox capture`` — Run PSG capture, real-time DSP, sleep/event analysis,
    and EDF/HTML/JSON/CSV report export.
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any, Sequence

from .interface import AcquisitionDevice
from .registry import create_device, list_drivers


def _add_connection_args(parser: argparse.ArgumentParser) -> None:
    """Attach universal driver selection and connection arguments to a subparser."""
    parser.add_argument("--driver", type=str, default="simulator/psg", help="Driver key (default: simulator/psg)")
    parser.add_argument("--host", type=str, default=None, help="Network host / IP address")
    parser.add_argument("--port", type=int, default=None, help="Network port number")
    parser.add_argument("--serial-port", type=str, default=None, help="Serial / Bluetooth COM port")
    parser.add_argument("--device-id", type=int, default=None, help="Numeric device ID")
    parser.add_argument("--serial", type=int, default=None, help="Device serial number")
    parser.add_argument("--realtime", action="store_true", help="Pace simulator at real-time cadence")
    parser.add_argument(
        "--opt",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Additional driver-specific keyword argument (repeatable)",
    )


def _coerce_value(raw: str) -> Any:
    """Coerce a CLI ``KEY=VALUE`` string into bool, int, float, or str."""
    low = raw.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(raw, 0)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        return raw


def _build_device(args: argparse.Namespace) -> AcquisitionDevice:
    """Instantiate an :class:`AcquisitionDevice` from parsed universal CLI arguments."""
    kwargs: dict[str, Any] = {}
    if args.host is not None:
        kwargs["host"] = args.host
    if args.port is not None:
        kwargs["port"] = args.port
    if args.serial_port is not None:
        kwargs["serial_port"] = args.serial_port
    if args.device_id is not None:
        kwargs["device_id"] = args.device_id
    if args.serial is not None:
        kwargs["serial"] = args.serial
    if args.driver.lower() == "simulator/psg":
        kwargs["realtime"] = args.realtime
    for item in args.opt:
        if "=" not in item:
            raise ValueError(f"--opt expects KEY=VALUE, got {item!r}")
        k, v = item.split("=", 1)
        kwargs[k.strip()] = _coerce_value(v.strip())
    return create_device(args.driver, **kwargs)


def _cmd_drivers(_args: argparse.Namespace) -> int:
    """List all registered hardware and universal acquisition drivers."""
    print("Registered Brainbox acquisition drivers:")
    for reg in list_drivers():
        print(f"  {reg.key:<22s} | {reg.vendor:<14s} {reg.model:<20s} | {reg.description}")
    return 0


def _cmd_info(args: argparse.Namespace) -> int:
    """Display device capabilities and channel table for any registered driver."""
    dev = _build_device(args)
    caps = dev.capabilities
    if not caps.channels:
        with dev:
            caps = dev.capabilities
    print(f"Device      : {caps.vendor} {caps.model} (driver={args.driver})")
    print(f"Serial      : {caps.serial or 'N/A'}")
    print(f"Rates (Hz)  : {', '.join(str(r) for r in caps.supported_rates)}")
    print(f"Impedance   : {'Yes' if caps.supports_impedance else 'No'}")
    print(f"Channels    : {len(caps.channels)}")
    for ch in list(caps.channels.values())[:24]:
        print(f"  [{ch.id:02d}] {ch.name:<12s} kind={ch.kind:<11s} unit={ch.unit:<5s} imp={'Y' if ch.supports_impedance else 'N'}")
    if len(caps.channels) > 24:
        print(f"  ... ({len(caps.channels) - 24} more channels)")
    return 0


def _cmd_impedance(args: argparse.Namespace) -> int:
    """Run an electrode impedance check on any impedance-capable driver."""
    from psg import build_standard_psg_montage

    dev = _build_device(args)
    with dev:
        caps = dev.capabilities
        if not caps.supports_impedance:
            print(f"{caps.vendor} {caps.model} does not support impedance measurement.", file=sys.stderr)
            return 1
        montage = build_standard_psg_montage(caps)
        dev.configure(montage)
        impedances = dev.measure_impedance(num_blocks=args.blocks)
        print(f"=== Electrode Impedance ({caps.vendor} {caps.model}) ===")
        for ch_name, z_ohm in impedances.items():
            status = "OK" if z_ohm < 10_000.0 else "HIGH"
            print(f"  {ch_name:<12s}: {z_ohm / 1000.0:6.2f} kOhm  [{status}]")
    return 0


def _cmd_capture(args: argparse.Namespace) -> int:
    """Run hardware-agnostic PSG capture, analysis, and EDF/HTML/JSON/CSV export."""
    import numpy as np

    from psg import (
        OxStatusCalibration,
        PulseCalibration,
        SpO2Calibration,
        analyze_psg_recording,
        build_standard_psg_montage,
        export_epochs_csv,
        export_report_html,
        export_report_json,
        save_recording,
        write_edf,
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    dev = _build_device(args)
    with dev:
        caps = dev.capabilities
        montage = build_standard_psg_montage(caps)
        cals: dict[int, Any] = {}
        for name, cal in (
            ("SpO2", SpO2Calibration()),
            ("Pulse", PulseCalibration()),
            ("Ox Status", OxStatusCalibration()),
        ):
            ch = caps.find_channel(name)
            if ch is not None:
                cals[ch.id] = cal
        dev.configure(montage, calibrations=cals)

        impedances: dict[str, float] = {}
        if not args.skip_impedance and caps.supports_impedance:
            impedances = dev.measure_impedance(num_blocks=caps.blocks_per_second)

        total_blocks = max(1, int(round(args.duration * caps.blocks_per_second)))
        buffers: dict[int, list[np.ndarray]] = {c.channel_id: [] for c in montage}
        dev.start_acquisition()
        for blk in dev.stream_blocks(max_blocks=total_blocks, apply_dsp=True):
            for cid, arr in blk.channels.items():
                buffers[cid].append(np.asarray(arr, dtype=np.float64))
        dev.stop_acquisition()

    signals = {cid: np.concatenate(chunks) for cid, chunks in buffers.items() if chunks}
    rates = {c.channel_id: c.sample_rate for c in montage}

    def _find(aliases: tuple[str, ...]) -> tuple[np.ndarray | None, int | None]:
        """Locate the first captured signal matching any semantic channel alias."""
        for alias in aliases:
            ch = dev.capabilities.find_channel(alias)
            if ch is not None and ch.id in signals:
                return signals[ch.id], rates[ch.id]
        return None, None

    eeg, eeg_rate = _find(("C3", "C4", "Fp1", "Fp2", "O1"))
    if eeg is None:
        first_cid = next(iter(signals))
        eeg, eeg_rate = signals[first_cid], rates[first_cid]
    airflow, airflow_rate = _find(("Airflow", "Flow", "Pressure"))
    spo2, spo2_rate = _find(("SpO2", "SaO2"))
    pulse, pulse_rate = _find(("Pulse", "HR"))
    position, position_rate = _find(("Position", "Body Position"))
    ecg, ecg_rate = _find(("ECG", "EKG"))
    leg_emg, leg_emg_rate = _find(("Leg EMG", "L Leg", "R Leg", "Leg"))

    report = analyze_psg_recording(
        eeg=eeg, eeg_rate=float(eeg_rate or 256),
        airflow=airflow, airflow_rate=airflow_rate,
        spo2=spo2, spo2_rate=spo2_rate,
        pulse=pulse, pulse_rate=pulse_rate,
        position=position, position_rate=position_rate,
        ecg=ecg, ecg_rate=ecg_rate,
        leg_emg=leg_emg, leg_emg_rate=leg_emg_rate,
    )
    save_recording(args.out, signals, montage, metadata={"driver": args.driver, "impedances_ohm": impedances})
    write_edf(f"{args.out}.edf", signals, montage)
    export_report_json(report, f"{args.out}_report.json")
    export_epochs_csv(report, f"{args.out}_epochs.csv")
    export_report_html(
        report,
        f"{args.out}_report.html",
        metadata={"driver": args.driver, "vendor": dev.vendor, "model": dev.model},
    )
    print(f"Captured {report.duration_s:.1f}s from {dev.vendor} {dev.model}; saved to {args.out}.*")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the universal ``brainbox`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="brainbox",
        description="Brainbox — Universal vendor-agnostic physiological acquisition & PSG CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_drv = sub.add_parser("drivers", help="List all registered acquisition drivers")
    p_drv.set_defaults(func=_cmd_drivers)

    p_info = sub.add_parser("info", help="Display device capabilities and channels")
    _add_connection_args(p_info)
    p_info.set_defaults(func=_cmd_info)

    p_imp = sub.add_parser("impedance", help="Measure electrode impedances")
    _add_connection_args(p_imp)
    p_imp.add_argument("--blocks", type=int, default=16, help="Blocks to average (default: 16)")
    p_imp.set_defaults(func=_cmd_impedance)

    p_cap = sub.add_parser("capture", help="Capture, analyze, and export a PSG session")
    _add_connection_args(p_cap)
    p_cap.add_argument("--duration", type=float, default=90.0, help="Capture duration in seconds (default: 90)")
    p_cap.add_argument("--skip-impedance", action="store_true", help="Skip pre-capture impedance check")
    p_cap.add_argument("--out", type=str, default="./output/psg_session", help="Output file prefix")
    p_cap.set_defaults(func=_cmd_capture)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the universal ``brainbox`` CLI."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
