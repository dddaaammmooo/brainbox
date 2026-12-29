"""Tests for the vendor-agnostic acquisition layer, adapters, registry, and PSG DSP."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from acquisition import (
    BaseAcquisitionDevice,
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceNotFoundError,
    DeviceRegistry,
    SampleBlock,
    create_device,
    list_drivers,
)
from acquisition.compumedics.grael.simulator import GraelSimulator
from psg import (
    LinearScaleCalibration,
    PolynomialCalibration,
    PulseCalibration,
    RealtimeIIRFilter,
    SpO2Calibration,
    StepCalibration,
    analyze_psg_recording,
    build_standard_psg_montage,
    compute_band_powers,
    compute_impedance_fft,
    export_epochs_csv,
    export_report_json,
    parse_calibration_xml,
    save_recording,
)


def test_builtin_drivers_registered() -> None:
    """The built-in drivers are in the registry."""
    keys = {d.key for d in list_drivers()}
    assert {"compumedics/grael", "compumedics/siesta", "compumedics/eseries", "simulator/psg"} <= keys
    with pytest.raises(DeviceNotFoundError):
        create_device("nonexistent/device")


def test_third_party_vendor_substitution() -> None:
    """Verify any third-party vendor/model can be plugged into DeviceRegistry."""

    class MockOpenBCICyton(BaseAcquisitionDevice):
        """A driver as another vendor might write it."""

        def __init__(self, port: str = "COM3") -> None:
            """Remember the port and describe the channels."""
            super().__init__()
            self.port = port
            self._seq = 0
            self._caps = DeviceCapabilities(
                vendor="OpenBCI",
                model="Cyton-8ch",
                channels={
                    0: ChannelInfo(0, "C3", "eeg", "V", (250,), supports_impedance=False),
                    1: ChannelInfo(1, "C4", "eeg", "V", (250,), supports_impedance=False),
                },
                supported_rates=(250,),
                supports_impedance=False,
                blocks_per_second=10,
                serial=port,
            )

        @property
        def capabilities(self) -> DeviceCapabilities:
            """What the device can do."""
            return self._caps

        def connect(self) -> None:
            """Do nothing, because there is no hardware."""
            pass

        def disconnect(self) -> None:
            """Stop acquisition."""
            self.stop_acquisition()

        def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
            """Accept any configuration."""
            pass

        def _read_raw_block(self, timeout_s: float) -> SampleBlock:
            """Return a block of generated samples."""
            t = (self._seq * 25 + np.arange(25)) / 250.0
            self._seq += 1
            return SampleBlock(
                sequence=self._seq,
                timestamp_s=float(t[0]),
                sample_rate=250,
                channels={
                    0: 40e-6 * np.sin(2.0 * np.pi * 10.0 * t),
                    1: 40e-6 * np.sin(2.0 * np.pi * 10.0 * t),
                },
            )

    reg = DeviceRegistry()
    reg.register("openbci/cyton", MockOpenBCICyton, vendor="OpenBCI", model="Cyton-8ch")
    dev = reg.create("openbci/cyton", port="COM9")

    with dev:
        assert dev.vendor == "OpenBCI"
        assert dev.model == "Cyton-8ch"
        montage = build_standard_psg_montage(dev.capabilities)
        assert [c.name for c in montage] == ["C3", "C4"]
        assert montage[0].sample_rate == 250
        dev.configure(montage)
        dev.start_acquisition()
        blocks = list(dev.stream_blocks(max_blocks=300))  # 30s @ 10 blk/s
        dev.stop_acquisition()

    eeg_c3 = np.concatenate([b.channels[0] for b in blocks])
    report = analyze_psg_recording(eeg=eeg_c3, eeg_rate=250.0)
    assert report.epoch_count == 1
    assert report.epochs[0].dominant_band == "alpha"


def _free_port(sock_type: int) -> int:
    """Return a port that is not in use."""
    import socket

    with socket.socket(socket.AF_INET, sock_type) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_grael_adapter_against_live_loopback_simulator() -> None:
    """Exercise GraelAdapter over real loopback UDP 5705 + TCP 5707 via GraelSimulator."""
    import socket

    cport = _free_port(socket.SOCK_DGRAM)
    sport = _free_port(socket.SOCK_STREAM)
    sim = GraelSimulator(device_id=77, bind="127.0.0.1", control_port=cport, stream_port=sport)
    sim.start()
    try:
        dev = create_device(
            "compumedics/grael",
            host="127.0.0.1",
            device_id=77,
            control_port=cport,
            stream_port=sport,
            timeout=3.0,
        )
        with dev:
            assert dev.vendor == "Compumedics"
            assert dev.model == "Grael"
            montage = [
                ChannelConfig(0, "Fp1", sample_rate=256, hp_filter=0.3, lp_filter=35.0),
                ChannelConfig(8, "C3", sample_rate=256, hp_filter=0.3, lp_filter=35.0),
            ]
            dev.configure(montage)
            dev.start_acquisition()
            blocks = list(dev.stream_blocks(max_blocks=4))
            dev.stop_acquisition()
        assert len(blocks) == 4
        assert len(blocks[0].channels[0]) == 16  # 256 Hz / 16 blocks/s
    finally:
        sim.stop()


def test_simulator_psg_end_to_end_and_storage(tmp_path: Path) -> None:
    """A simulated study can be recorded, analysed, and stored."""
    dev = create_device("simulator/psg", realtime=False, seed=11)
    buffers: dict[int, list[np.ndarray]] = {}
    with dev:
        montage = build_standard_psg_montage(dev.capabilities)
        dev.configure(montage)
        impedances = dev.measure_impedance(num_blocks=16)
        assert "C3" in impedances and 2000.0 < impedances["C3"] < 15000.0

        buffers = {c.channel_id: [] for c in montage}
        dev.start_acquisition()
        for blk in dev.stream_blocks(max_blocks=90 * 16):
            for cid, arr in blk.channels.items():
                buffers[cid].append(arr)
        dev.stop_acquisition()

    sigs = {cid: np.concatenate(chunks) for cid, chunks in buffers.items()}
    c3_id = dev.capabilities.find_channel("C3").id
    flow_id = dev.capabilities.find_channel("Airflow").id
    spo2_id = dev.capabilities.find_channel("SpO2").id
    pulse_id = dev.capabilities.find_channel("Pulse").id
    pos_id = dev.capabilities.find_channel("Position").id

    report = analyze_psg_recording(
        eeg=sigs[c3_id], eeg_rate=256,
        airflow=sigs[flow_id], airflow_rate=64,
        spo2=sigs[spo2_id], spo2_rate=16,
        pulse=sigs[pulse_id], pulse_rate=16,
        position=sigs[pos_id], position_rate=16,
    )
    assert report.epoch_count == 3
    assert report.epochs[0].dominant_band == "alpha"
    assert report.epochs[1].dominant_band == "delta"
    assert len(report.respiratory_events) >= 2
    assert report.desaturation_count >= 2

    npz, meta = save_recording(tmp_path / "rec", sigs, montage)
    assert npz.exists() and meta.exists()
    assert export_report_json(report, tmp_path / "rep.json").exists()
    assert export_epochs_csv(report, tmp_path / "ep.csv").exists()


def test_calibrations_and_dsp_primitives() -> None:
    """Calibrations and basic signal functions give known results."""
    x = np.array([0.0, 1.0, 2.0])
    assert np.allclose(LinearScaleCalibration(2.0).apply(x), [0.0, 2.0, 4.0])
    assert np.allclose(PolynomialCalibration((1.0, 2.0, 3.0)).apply(x), [1.0, 6.0, 17.0])
    assert np.allclose(StepCalibration((1.0, 3.0)).apply(np.array([0.5, 2.0, 5.0])), [0.0, 1.0, 2.0])
    assert np.allclose(SpO2Calibration().apply(np.array([98.0, 120.0])), [98.0, 0.0])
    assert np.allclose(PulseCalibration().apply(np.array([70.0, 255.0])), [70.0, 0.0])
    assert np.allclose(
        parse_calibration_xml("<CALIBRATION><POINT><VALUE>0,5</VALUE></POINT><POINT><VALUE>2</VALUE></POINT></CALIBRATION>")
        .apply(np.array([3.0])),
        [6.5],
    )

    fs = 256.0
    t = np.arange(int(fs * 2)) / fs
    sig = 5000.0 * 1e-6 * np.sqrt(2.0) * np.sin(2.0 * np.pi * 16.0 * t)
    assert abs(compute_impedance_fft(sig, fs, 16.0, 1e-6) - 5000.0) / 5000.0 < 0.02

    flt = RealtimeIIRFilter(fs, hp_hz=0.3, lp_hz=35.0, notch_hz=50.0)
    mixed = np.sin(2.0 * np.pi * 10.0 * t) + np.sin(2.0 * np.pi * 50.0 * t)
    out = np.concatenate([flt.process(mixed[i : i + 16]) for i in range(0, len(mixed), 16)])
    assert compute_band_powers(out[128:], fs)["alpha"] > 0.85


def test_example_cli_runs(tmp_path: Path) -> None:
    """The example program runs."""
    script = Path(__file__).resolve().parents[1] / "examples" / "psg_capture_analyze.py"
    res_list = subprocess.run([sys.executable, str(script), "--list-drivers"], capture_output=True, text=True, check=True)
    assert "compumedics/grael" in res_list.stdout
    assert "simulator/psg" in res_list.stdout

    out_prefix = tmp_path / "cli_demo"
    res_run = subprocess.run(
        [sys.executable, str(script), "--driver", "simulator/psg", "--duration", "60", "--out", str(out_prefix)],
        capture_output=True, text=True, check=True,
    )
    assert "PSG Analysis Summary" in res_run.stdout
    assert "Sleep Architecture" in res_run.stdout
    assert "Cardiac" in res_run.stdout
    assert "Limb Movements" in res_run.stdout
    assert (tmp_path / "cli_demo.npz").exists()
    assert (tmp_path / "cli_demo.edf").exists()
    assert (tmp_path / "cli_demo_report.json").exists()
    assert (tmp_path / "cli_demo_epochs.csv").exists()
    assert (tmp_path / "cli_demo_report.html").exists()
