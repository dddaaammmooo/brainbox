"""Vendor- and model-agnostic PSG capture & analysis example application.

Works with any hardware registered in ``compumedics.acquisition`` (Compumedics
Grael, Siesta, E-Series, built-in synthetic simulator, or any third-party vendor
driver registered via ``register_driver`` or the ``compumedics.drivers`` entry point).

Usage:
    python examples/psg_capture_analyze.py --list-drivers
    python examples/psg_capture_analyze.py --driver simulator/psg --duration 90 --out ./output/demo
    python examples/psg_capture_analyze.py --driver compumedics/grael --host 192.168.1.50 --device-id 1 --duration 300
    python examples/psg_capture_analyze.py --driver compumedics/siesta --host 192.168.0.50 --serial 1234 --duration 300
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any

import numpy as np

# Allow running directly from a source checkout
_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from acquisition import (  # noqa: E402
    AcquisitionDevice,
    create_device,
    list_drivers,
)
from psg import (  # noqa: E402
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


def _build_calibrations(device: AcquisitionDevice) -> dict[int, Any]:
    """Attach semantic calibrations by channel name rather than hardcoded IDs."""
    cals: dict[int, Any] = {}
    caps = device.capabilities
    for name, cal in (
        ("SpO2", SpO2Calibration()),
        ("Pulse", PulseCalibration()),
        ("Ox Status", OxStatusCalibration()),
    ):
        ch = caps.find_channel(name)
        if ch is not None:
            cals[ch.id] = cal
    return cals


def _find_signal(
    signals: dict[int, np.ndarray],
    rates: dict[int, int],
    device: AcquisitionDevice,
    aliases: tuple[str, ...],
) -> tuple[np.ndarray | None, int | None]:
    """Locate the first captured signal matching any semantic channel alias."""
    for alias in aliases:
        ch = device.capabilities.find_channel(alias)
        if ch is not None and ch.id in signals:
            return signals[ch.id], rates[ch.id]
    return None, None


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the command-line argument parser for the PSG capture & analysis tool."""
    p = argparse.ArgumentParser(description="Hardware-agnostic PSG capture & analysis tool")
    p.add_argument("--list-drivers", action="store_true", help="List available hardware drivers and exit")
    p.add_argument("--driver", type=str, default="simulator/psg", help="Driver key (default: simulator/psg)")
    p.add_argument("--host", type=str, default=None, help="Device IP/hostname (for networked drivers)")
    p.add_argument("--device-id", type=int, default=None, help="Device ID (for Grael / E-Series)")
    p.add_argument("--serial", type=int, default=None, help="Device serial number (for Siesta)")
    p.add_argument("--duration", type=float, default=90.0, help="Capture duration in seconds (default: 90)")
    p.add_argument("--realtime", action="store_true", help="Pace simulator at real-time block cadence")
    p.add_argument("--skip-impedance", action="store_true", help="Skip pre-capture impedance check")
    p.add_argument("--out", type=str, default="./output/psg_session", help="Output file prefix")
    return p


def main(argv: list[str] | None = None) -> int:
    """Run the PSG capture, impedance check, analysis, and report export workflow."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    args = build_arg_parser().parse_args(argv)

    if args.list_drivers:
        print("Registered acquisition drivers:")
        for reg in list_drivers():
            print(f"  {reg.key:<22s} | {reg.vendor:<12s} {reg.model:<14s} | {reg.description}")
        return 0

    driver_kwargs: dict[str, Any] = {}
    if args.host is not None:
        driver_kwargs["host"] = args.host
    if args.device_id is not None:
        driver_kwargs["device_id"] = args.device_id
    if args.serial is not None:
        driver_kwargs["serial"] = args.serial
    if args.driver.lower() == "simulator/psg":
        driver_kwargs["realtime"] = args.realtime

    device = create_device(args.driver, **driver_kwargs)
    events_log: list[str] = []
    device.on_patient_button = lambda ts: events_log.append(f"PatientButton@{ts:.1f}s")
    device.on_trigger = lambda tr: events_log.append(f"Trigger(val={tr.value})@{tr.timestamp_ms}ms")

    impedances: dict[str, float] = {}
    with device:
        caps = device.capabilities
        print(f"Connected: {caps.vendor} {caps.model} (serial={caps.serial or 'N/A'}, {len(caps.channels)} channels)")

        montage = build_standard_psg_montage(caps)
        calibrations = _build_calibrations(device)
        device.configure(montage, calibrations=calibrations)

        if not args.skip_impedance and caps.supports_impedance:
            impedances = device.measure_impedance(num_blocks=caps.blocks_per_second)
            print("\n=== Electrode Impedance Check ===")
            for ch_name, z_ohm in impedances.items():
                status = "OK" if z_ohm < 10_000.0 else "HIGH"
                print(f"  {ch_name:<10s}: {z_ohm / 1000.0:6.2f} kOhm  [{status}]")

        total_blocks = max(1, int(round(args.duration * caps.blocks_per_second)))
        buffers: dict[int, list[np.ndarray]] = {c.channel_id: [] for c in montage}
        print(f"\n=== Capturing {args.duration:.1f}s ({total_blocks} blocks @ {caps.blocks_per_second} blk/s) ===")
        device.start_acquisition()
        for block in device.stream_blocks(max_blocks=total_blocks, apply_dsp=True):
            for cid, arr in block.channels.items():
                buffers[cid].append(np.asarray(arr, dtype=np.float64))
        device.stop_acquisition()

    signals = {cid: np.concatenate(chunks) for cid, chunks in buffers.items() if chunks}
    rates = {c.channel_id: c.sample_rate for c in montage}

    npz_path, meta_path = save_recording(
        args.out,
        signals,
        montage,
        metadata={
            "driver": args.driver,
            "vendor": device.vendor,
            "model": device.model,
            "impedances_ohm": impedances,
            "events": events_log,
        },
    )

    eeg, eeg_rate = _find_signal(signals, rates, device, ("C3", "C4", "Fp1", "Fp2", "O1"))
    if eeg is None:
        first_cid = next(iter(signals))
        eeg, eeg_rate = signals[first_cid], rates[first_cid]
    airflow, airflow_rate = _find_signal(signals, rates, device, ("Airflow", "Flow", "Pressure"))
    spo2, spo2_rate = _find_signal(signals, rates, device, ("SpO2", "SaO2"))
    pulse, pulse_rate = _find_signal(signals, rates, device, ("Pulse", "HR"))
    position, position_rate = _find_signal(signals, rates, device, ("Position", "Body Position"))
    ecg, ecg_rate = _find_signal(signals, rates, device, ("ECG", "EKG"))
    leg_emg, leg_emg_rate = _find_signal(signals, rates, device, ("Leg EMG", "L Leg", "R Leg", "Leg"))

    report = analyze_psg_recording(
        eeg=eeg,
        eeg_rate=float(eeg_rate or 256),
        airflow=airflow,
        airflow_rate=airflow_rate,
        spo2=spo2,
        spo2_rate=spo2_rate,
        pulse=pulse,
        pulse_rate=pulse_rate,
        position=position,
        position_rate=position_rate,
        ecg=ecg,
        ecg_rate=ecg_rate,
        leg_emg=leg_emg,
        leg_emg_rate=leg_emg_rate,
        epoch_duration_s=30.0,
    )

    edf_path = write_edf(f"{args.out}.edf", signals, montage)
    report_json = export_report_json(report, f"{args.out}_report.json")
    epochs_csv = export_epochs_csv(report, f"{args.out}_epochs.csv")
    report_html = export_report_html(
        report,
        f"{args.out}_report.html",
        metadata={"driver": args.driver, "vendor": device.vendor, "model": device.model},
    )

    print("\n=== PSG Analysis Summary ===")
    print(f"  Device             : {device.vendor} {device.model} ({args.driver})")
    print(f"  Duration           : {report.duration_s:.1f} s ({report.epoch_count} epochs)")
    if report.sleep_stats is not None:
        ss = report.sleep_stats
        print(
            f"  Sleep Architecture : TIB={ss.tib_min:.1f}m, TST={ss.tst_min:.1f}m, "
            f"SE={ss.sleep_efficiency_pct:.1f}%, WASO={ss.waso_min:.1f}m, "
            f"Hypnogram={' '.join(ss.hypnogram)}"
        )
    print(f"  Respiratory Events : {len(report.respiratory_events)} (est. AHI: {report.estimated_ahi:.1f} /hr)")
    print(
        f"  SpO2 Desaturations : {report.desaturation_count} >=3% (ODI3: {report.estimated_odi:.1f}/hr), "
        f"{report.desaturation_count_4pct} >=4% (ODI4: {report.estimated_odi_4pct:.1f}/hr)"
    )
    if report.mean_spo2 is not None and report.min_spo2 is not None:
        print(
            f"  SpO2 Mean / Min    : {report.mean_spo2:.1f}% / {report.min_spo2:.1f}% "
            f"(T90: {report.pct_time_spo2_below_90:.1f}%, T88: {report.pct_time_spo2_below_88:.1f}%)"
        )
    print(f"  Cortical Arousals  : {len(report.arousals)} (AI: {report.arousal_index:.1f} /hr)")
    plm_n = sum(1 for m in report.limb_movements if m.is_plm)
    print(f"  Limb Movements     : {len(report.limb_movements)} total, {plm_n} PLM (PLMI: {report.plm_index:.1f} /hr)")
    if report.cardiac is not None and report.cardiac.mean_hr_bpm is not None:
        c = report.cardiac
        hrv_str = f", RMSSD={c.rmssd_ms:.1f}ms, SDNN={c.sdnn_ms:.1f}ms" if c.rmssd_ms is not None else ""
        print(
            f"  Cardiac            : {c.mean_hr_bpm:.1f} bpm (min {c.min_hr_bpm:.1f}, max {c.max_hr_bpm:.1f}"
            f"{hrv_str}, R-peaks={c.r_peak_count}, events={len(c.events)})"
        )
    elif report.mean_pulse_bpm is not None:
        print(f"  Mean Pulse         : {report.mean_pulse_bpm:.1f} bpm")
    if report.position_percentages:
        pos_str = ", ".join(f"{k} {v:.1f}%" for k, v in report.position_percentages.items())
        print(f"  Body Position      : {pos_str}")
    if events_log:
        print(f"  Device Events      : {', '.join(events_log)}")

    print("\n=== 30s Epoch EEG Spectral Breakdown ===")
    for ep in report.epochs:
        b = ep.eeg_bands
        st = report.sleep_stats.hypnogram[ep.epoch_index] if report.sleep_stats else "U"
        print(
            f"  Epoch {ep.epoch_index:02d} ({ep.start_s:5.0f}s) [{st}] | dom={ep.dominant_band:<5s} | "
            f"D={b['delta']*100:4.1f}% T={b['theta']*100:4.1f}% A={b['alpha']*100:4.1f}% "
            f"S={b['sigma']*100:4.1f}% B={b['beta']*100:4.1f}% | "
            f"SpO2={ep.mean_spo2 or 0:4.1f}% | Pos={ep.body_position or 'N/A'}"
        )

    print(f"\nSaved recording : {npz_path}, {meta_path}, {edf_path}")
    print(f"Saved reports   : {report_json}, {epochs_csv}, {report_html}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
