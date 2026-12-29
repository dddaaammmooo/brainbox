"""Comprehensive tests for all direct-protocol and universal Brainbox adapters."""

from __future__ import annotations

import socket
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from acquisition import ChannelConfig, SampleBlock, create_device, list_drivers
from acquisition.biosemi.activetwo import BIOSEMI_LSB_VOLTS, decode_biosemi_block
from acquisition.brainvision.rda import encode_rda_data32, encode_rda_start
from acquisition.freeeeg.freeeeg32 import decode_freeeeg32_frame, encode_freeeeg32_frame
from acquisition.gtec.unicorn import decode_unicorn_frame, encode_unicorn_frame
from acquisition.interaxon.muse import decode_muse_eeg_packet, encode_muse_eeg_packet
from acquisition.mentalab.explore import decode_explore_packet, encode_explore_packet
from acquisition.openbci.cyton import decode_openbci_packet, encode_openbci_packet
from acquisition.plux.bitalino import decode_bitalino_frame, encode_bitalino_frame
from acquisition.types import DeviceConfigurationError


def test_all_17_drivers_registered() -> None:
    """Verify every built-in, direct-protocol, and universal driver is registered."""
    keys = {d.key for d in list_drivers()}
    expected = {
        "simulator/psg",
        "compumedics/grael",
        "compumedics/siesta",
        "compumedics/eseries",
        "compumedics/neuvo",
        "compumedics/nuamps",
        "compumedics/synamps",
        "brainvision/rda",
        "biosemi/activetwo",
        "openbci/cyton",
        "gtec/unicorn",
        "plux/bitalino",
        "mentalab/explore",
        "interaxon/muse",
        "freeeeg/freeeeg32",
        "lsl/inlet",
        "brainflow/board",
    }
    assert expected <= keys

    # Verify 1:1 structural pattern: src/acquisition/{vendor}/{device}/adapter.py
    acq_root = Path(__file__).resolve().parents[1] / "src" / "acquisition"
    for key in expected:
        vendor, device = key.split("/", 1)
        assert (acq_root / vendor / device / "adapter.py").is_file(), f"Missing {vendor}/{device}/adapter.py"
        assert (acq_root / vendor / device / "__init__.py").is_file(), f"Missing {vendor}/{device}/__init__.py"


def test_brainvision_rda_loopback_tcp() -> None:
    """Exercise BrainVisionRDAAdapter over a real loopback TCP server."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    start_pkt = encode_rda_start(["Fp1", "C3"], sample_rate_hz=500, resolutions_uv=[0.5, 0.5])
    # Raw values in resolution units: 200.0 * 0.5 uV = 100 uV = 1e-4 V
    data_mat = np.full((2, 25), 200.0, dtype=np.float32)
    data_pkt = encode_rda_data32(block_num=1, samples_ch_by_pt=data_mat, markers=[(5, 1, "S 1")])

    def _serve() -> None:
        """Send the prepared messages to one client."""
        conn, _ = srv.accept()
        with conn:
            conn.sendall(start_pkt + data_pkt)

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        dev = create_device("brainvision/rda", host="127.0.0.1", port=port, timeout_s=3.0)
        with dev:
            assert dev.vendor == "Brain Products"
            assert list(dev.capabilities.channels[i].name for i in range(2)) == ["Fp1", "C3"]
            dev.configure([ChannelConfig(0, "Fp1", 500), ChannelConfig(1, "C3", 500)])
            dev.start_acquisition()
            blk = dev.read_block(apply_dsp=False)
            assert blk.sequence == 1
            assert np.allclose(blk.channels[0], 1e-4, atol=1e-9)
            assert len(blk.triggers) == 1 and blk.triggers[0].label == "S 1"
    finally:
        srv.close()
        t.join(timeout=2.0)


def test_biosemi_activetwo_loopback_tcp() -> None:
    """Exercise BioSemiActiveTwoAdapter over a real loopback TCP server (24-bit LE)."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    # 2 channels x 4 samples, channel 0 = +1000 counts, channel 1 = -1000 counts
    raw_bytes = bytearray()
    for _ in range(4):
        raw_bytes += (1000).to_bytes(3, "little", signed=True)
        raw_bytes += (-1000).to_bytes(3, "little", signed=True)

    def _serve() -> None:
        """Send the prepared samples to one client."""
        conn, _ = srv.accept()
        with conn:
            conn.sendall(bytes(raw_bytes))

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        dev = create_device(
            "biosemi/activetwo",
            host="127.0.0.1",
            port=port,
            n_channels=2,
            sample_rate=512,
            samples_per_block=4,
            bytes_per_sample=3,
        )
        with dev:
            dev.configure([ChannelConfig(0, "A1", 512), ChannelConfig(1, "A2", 512)])
            dev.start_acquisition()
            blk = dev.read_block(apply_dsp=False)
            assert np.allclose(blk.channels[0], 1000 * BIOSEMI_LSB_VOLTS)
            assert np.allclose(blk.channels[1], -1000 * BIOSEMI_LSB_VOLTS)
    finally:
        srv.close()
        t.join(timeout=2.0)

    # Also verify direct 32-bit decode helper
    raw32 = np.array([[100, -100]], dtype="<i4").tobytes()
    dec = decode_biosemi_block(raw32, n_channels=2, samples_per_block=1, bytes_per_sample=4)
    assert np.allclose(dec[:, 0], [100 * BIOSEMI_LSB_VOLTS, -100 * BIOSEMI_LSB_VOLTS])


def test_openbci_cyton_loopback_tcp() -> None:
    """Exercise OpenBCICytonAdapter over a real loopback TCP bridge."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)

    eeg = np.array([10e-6, -20e-6, 30e-6, -40e-6, 5e-6, 0.0, 15e-6, -15e-6])
    stream_bytes = b"".join(encode_openbci_packet(i, eeg) for i in range(5))
    received_cmds = bytearray()

    def _serve() -> None:
        """Receive the start command and send the prepared packets."""
        conn, _ = srv.accept()
        with conn:
            cmd = conn.recv(16)
            received_cmds.extend(cmd)
            conn.sendall(stream_bytes)

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        dev = create_device("openbci/cyton", tcp_host="127.0.0.1", tcp_port=port, samples_per_block=5)
        with dev:
            dev.configure([ChannelConfig(0, "Fp1", 250), ChannelConfig(1, "Fp2", 250)])
            dev.start_acquisition()
            blk = dev.read_block(apply_dsp=False)
            assert np.allclose(blk.channels[0], 10e-6, atol=1e-7)
            assert np.allclose(blk.channels[1], -20e-6, atol=1e-7)
    finally:
        srv.close()
        t.join(timeout=2.0)
    assert b"b" in received_cmds


def _read_cyton_blocks(stream: bytes, n_blocks: int = 1, **options: Any) -> list[SampleBlock]:
    """Serve ``stream`` over loopback TCP and read it back through the Cyton adapter."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def _serve() -> None:
        """Send the prepared stream to one client."""
        conn, _ = srv.accept()
        with conn:
            conn.recv(16)
            conn.sendall(stream)
            conn.recv(16)

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        dev = create_device("openbci/cyton", tcp_host="127.0.0.1", tcp_port=srv.getsockname()[1], **options)
        with dev:
            rate = dev.capabilities.supported_rates[0]
            dev.configure([ChannelConfig(i, c.name, rate) for i, c in dev.capabilities.channels.items()])
            dev.start_acquisition()
            return [dev.read_block(apply_dsp=False) for _ in range(n_blocks)]
    finally:
        srv.close()
        t.join(timeout=2.0)


def _cyton_packet(n: int, daisy: bool = False) -> bytes:
    """Encode packet ``n``; its channels hold ``n`` uV plus 0.1 uV per (1-based) channel number."""
    first = 9 if daisy and n % 2 == 0 else 1
    return encode_openbci_packet(n, (n + 0.1 * np.arange(first, first + 8)) * 1e-6)


def test_openbci_daisy_pairs_packets_into_16_channels() -> None:
    """Even packets fill channels 9-16 and odd packets channels 1-8, across counter wrap."""
    stream = b"".join(_cyton_packet(n % 256, daisy=True) for n in range(280))
    blk1, blk2 = _read_cyton_blocks(stream, n_blocks=2, daisy=True, samples_per_block=70)
    assert blk1.sample_rate == 125 and sorted(blk1.channels) == list(range(16))
    pairs = np.arange(140) % 128
    for ch in range(16):
        got = np.concatenate([blk1.channels[ch], blk2.channels[ch]])
        counter = 2 * pairs + (1 if ch < 8 else 0)
        assert np.allclose(got, (counter + 0.1 * (ch + 1)) * 1e-6, atol=2e-8)
    assert blk2.metadata == {"dropped_samples": 0, "dropped_samples_total": 0}


@pytest.mark.parametrize(
    ("lost", "expected_pairs"),
    [
        ({4}, [0, 1, 3, 4]),  # Daisy half lost
        ({5}, [0, 1, 3, 4]),  # board half lost
        ({3, 4}, [0, 3, 4, 5]),  # halves of adjacent pairs must not be merged
        ({0}, [1, 2, 3, 4]),  # stream joined mid-pair
    ],
)
def test_openbci_daisy_lost_packet_drops_whole_pair(lost: set[int], expected_pairs: list[int]) -> None:
    """A lost half discards its pair without misaligning later samples."""
    stream = b"".join(_cyton_packet(n, daisy=True) for n in range(14) if n not in lost)
    (blk,) = _read_cyton_blocks(stream, daisy=True, samples_per_block=4)
    pairs = np.array(expected_pairs)
    assert np.allclose(blk.channels[0], (2 * pairs + 1.1) * 1e-6, atol=2e-8)
    assert np.allclose(blk.channels[8], (2 * pairs + 0.9) * 1e-6, atol=2e-8)
    assert blk.metadata["dropped_samples"] == pairs[-1] - pairs[0] - 3


def test_openbci_daisy_rejects_wifi_shield_framing() -> None:
    """Repeated sample numbers mean a different pairing scheme and must not be misread."""
    stream = b"".join(_cyton_packet(n // 2) for n in range(8))
    with pytest.raises(DeviceConfigurationError, match="Wi-Fi Shield"):
        _read_cyton_blocks(stream, daisy=True, samples_per_block=2)


def test_openbci_cyton_reports_dropped_samples() -> None:
    """Counter gaps, including across the 255 -> 0 wrap, are reported per block and in total."""
    counters = [250, 251, 254, 255, 1, 2, 3, 4]
    blk1, blk2 = _read_cyton_blocks(
        b"".join(_cyton_packet(n) for n in counters), n_blocks=2, samples_per_block=4
    )
    assert blk1.metadata == {"dropped_samples": 2, "dropped_samples_total": 2}
    assert blk2.metadata == {"dropped_samples": 1, "dropped_samples_total": 3}


def test_openbci_cyton_resyncs_after_truncated_packet() -> None:
    """Lost bytes cost only the damaged packet, even with ``0xA0`` inside the payload."""
    truncated = bytearray(_cyton_packet(1)[:20])
    truncated[10] = 0xA0
    stream = _cyton_packet(0) + bytes(truncated) + _cyton_packet(2) + _cyton_packet(3)
    (blk,) = _read_cyton_blocks(stream, samples_per_block=3)
    assert np.allclose(blk.channels[0], np.array([0.1, 2.1, 3.1]) * 1e-6, atol=2e-8)
    assert blk.metadata["dropped_samples"] == 1


def test_direct_binary_codecs_roundtrip() -> None:
    """Verify exact round-trip codecs for Unicorn, BITalino, Explore, Muse, and FreeEEG32."""
    # OpenBCI
    ob = np.linspace(-50e-6, 50e-6, 8)
    snum, ob_dec, _ = decode_openbci_packet(encode_openbci_packet(7, ob))
    assert snum == 7 and np.allclose(ob_dec, ob, atol=1e-7)

    # g.tec Unicorn
    uni = np.linspace(-100e-6, 100e-6, 8)
    cnt, uni_dec, batt = decode_unicorn_frame(encode_unicorn_frame(42, uni, battery_pct=80))
    assert cnt == 42 and batt == 80 and np.allclose(uni_dec, uni, atol=1e-6)

    # PLUX BITalino + CRC4 validation
    bf = encode_bitalino_frame(seq=9, analog_6ch=(512, 100, 1023, 0, 63, 12), digital=0b1010)
    seq, vals, dig = decode_bitalino_frame(bf)
    assert seq == 9 and dig == 0b1010 and list(vals) == [512, 100, 1023, 0, 63, 12]
    bad_bf = bf[:-1] + bytes([bf[-1] ^ 0x01])
    with pytest.raises(ValueError, match="CRC4"):
        decode_bitalino_frame(bad_bf)

    # Mentalab Explore
    exp_in = np.full((8, 4), 25e-6)
    ts, exp_out = decode_explore_packet(encode_explore_packet(12345, exp_in), n_channels=8)
    assert ts == 12345 and np.allclose(exp_out, exp_in, atol=1e-7)

    # Interaxon Muse 2 / S + MuseAdapter
    muse_in = np.linspace(-50e-6, 50e-6, 12)
    idx, muse_out = decode_muse_eeg_packet(encode_muse_eeg_packet(99, muse_in))
    assert idx == 99 and np.allclose(muse_out, muse_in, atol=1e-6)

    pkt_bytes = encode_muse_eeg_packet(1, muse_in)
    muse_dev = create_device("interaxon/muse", packet_source=lambda: {0: pkt_bytes, 1: pkt_bytes})
    with muse_dev:
        muse_dev.configure([ChannelConfig(0, "TP9", 256), ChannelConfig(1, "AF7", 256)])
        muse_dev.start_acquisition()
        blk = muse_dev.read_block(apply_dsp=False)
        assert len(blk.channels[0]) == 12

    # FreeEEG32
    fe_in = np.linspace(-80e-6, 80e-6, 32)
    fcnt, fe_out = decode_freeeeg32_frame(encode_freeeeg32_frame(11, fe_in))
    assert fcnt == 11 and np.allclose(fe_out, fe_in, atol=1e-7)


def test_universal_lsl_and_brainflow_adapters() -> None:
    """Verify LSLInletAdapter and BrainFlowAdapter with injected mock backends."""

    class _MockLSLInfo:
        """Description of an LSL stream."""

        def name(self) -> str:
            """Return the name of the stream."""
            return "LabEEG"

        def channel_count(self) -> int:
            """Return the number of channels."""
            return 2

        def nominal_srate(self) -> float:
            """Return the sampling rate."""
            return 256.0

        def source_id(self) -> str:
            """Return the identifier of the source."""
            return "lsl-001"

        def as_xml(self) -> str:
            """Return the channel labels and units as XML."""
            return (
                "<info><desc><channels>"
                "<channel><label>C3</label><unit>V</unit><type>EEG</type></channel>"
                "<channel><label>C4</label><unit>V</unit><type>EEG</type></channel>"
                "</channels></desc></info>"
            )

    class _MockInlet:
        """An LSL inlet without a network."""

        def info(self) -> _MockLSLInfo:
            """Return the description of the stream."""
            return _MockLSLInfo()

        def pull_chunk(self, timeout: float = 1.0, max_samples: int = 16) -> tuple[list[list[float]], list[float]]:
            """Return a few samples with their times."""
            return ([[1e-5, -1e-5]] * max_samples, [100.0 + i / 256.0 for i in range(max_samples)])

    lsl_dev = create_device("lsl/inlet", inlet=_MockInlet(), chunk_samples=16)
    with lsl_dev:
        assert lsl_dev.capabilities.channels[0].name == "C3"
        lsl_dev.configure([ChannelConfig(0, "C3", 256), ChannelConfig(1, "C4", 256)])
        lsl_dev.start_acquisition()
        blk = lsl_dev.read_block(apply_dsp=False)
        assert np.allclose(blk.channels[0], 1e-5)

    class _MockBrainFlowBoard:
        """A BrainFlow board without hardware."""

        def prepare_session(self) -> None:
            """Do nothing."""
            pass

        def start_stream(self) -> None:
            """Do nothing."""
            pass

        def stop_stream(self) -> None:
            """Do nothing."""
            pass

        def get_board_data(self, n: int) -> np.ndarray:
            """Return samples in the layout of BrainFlow."""
            # BrainFlow returns microvolts (50 uV -> 5e-5 V)
            return np.full((2, n), 50.0, dtype=np.float64)

    bf_dev = create_device(
        "brainflow/board",
        board=_MockBrainFlowBoard(),
        sample_rate=250,
        chunk_samples=25,
        channel_names=["Fp1", "Fp2"],
    )
    with bf_dev:
        bf_dev.configure([ChannelConfig(0, "Fp1", 250), ChannelConfig(1, "Fp2", 250)])
        bf_dev.start_acquisition()
        blk = bf_dev.read_block(apply_dsp=False)
        assert np.allclose(blk.channels[0], 5e-5)
