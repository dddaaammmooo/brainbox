"""OpenBCI Cyton (8-ch) / Cyton+Daisy (16-ch) documented binary protocol adapter.

Implements the official OpenBCI 33-byte binary packet format and ASCII control
command set (``b`` start, ``s`` stop, ``v`` soft-reset/version, ``z..Z`` ADS1299
lead-off impedance) over either a USB serial port (via optional ``pyserial``)
or a raw TCP socket (serial-to-TCP bridge).

With a Daisy module attached the board still sends 250 packets/s and increments
the sample counter on every packet, but alternates the two ADS1299 chips: even
counters carry Daisy channels 9-16 and odd counters carry board channels 1-8.
Packets ``(2k, 2k + 1)`` therefore form one 16-channel sample at 125 Hz.

The Wi-Fi Shield uses a different framing (both packets of a pair share one
counter value, board first) and is not supported.
"""

from __future__ import annotations

import socket
import struct
import time
from typing import Any

import numpy as np

from ...interface import BaseAcquisitionDevice
from ...types import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConfigurationError,
    DeviceConnectionError,
    SampleBlock,
)

OPENBCI_START_BYTE: int = 0xA0
OPENBCI_PACKET_SIZE: int = 33
OPENBCI_ADS1299_SCALE_V: float = 4.5 / 24.0 / float((1 << 23) - 1)  # Gain=24x, Vref=4.5V
OPENBCI_ACCEL_SCALE_G: float = 0.002 / 16.0


def decode_openbci_packet(
    packet: bytes,
    scale_v: float = OPENBCI_ADS1299_SCALE_V,
) -> tuple[int, np.ndarray, tuple[float, float, float]]:
    """Decode one 33-byte OpenBCI Cyton binary packet.

    Args:
        packet: 33-byte frame starting with ``0xA0`` and ending with ``0xC0..0xCF``.
        scale_v: ADS1299 Volts-per-count scaling factor.

    Returns:
        Tuple of ``(sample_index, eeg_8ch_volts, (aux0, aux1, aux2))``.

    Raises:
        ValueError: If packet length, start byte, or stop byte is invalid.
    """
    if len(packet) != OPENBCI_PACKET_SIZE:
        raise ValueError(f"OpenBCI packet must be 33 bytes, got {len(packet)}")
    if packet[0] != OPENBCI_START_BYTE or not (0xC0 <= packet[32] <= 0xCF):
        raise ValueError(f"Invalid OpenBCI framing bytes: start=0x{packet[0]:02X}, stop=0x{packet[32]:02X}")

    sample_num = packet[1]
    eeg = np.empty(8, dtype=np.float64)
    for ch in range(8):
        off = 2 + ch * 3
        val = (packet[off] << 16) | (packet[off + 1] << 8) | packet[off + 2]
        if val >= 0x800000:
            val -= 0x1000000
        eeg[ch] = val * scale_v

    ax, ay, az = struct.unpack_from(">hhh", packet, 26)
    aux = (ax * OPENBCI_ACCEL_SCALE_G, ay * OPENBCI_ACCEL_SCALE_G, az * OPENBCI_ACCEL_SCALE_G)
    return sample_num, eeg, aux


def encode_openbci_packet(
    sample_num: int,
    eeg_volts: np.ndarray,
    aux_counts: tuple[int, int, int] = (0, 0, 0),
    scale_v: float = OPENBCI_ADS1299_SCALE_V,
) -> bytes:
    """Encode 8 EEG channel values (Volts) into a 33-byte OpenBCI Cyton packet."""
    buf = bytearray(OPENBCI_PACKET_SIZE)
    buf[0] = OPENBCI_START_BYTE
    buf[1] = sample_num & 0xFF
    for ch in range(8):
        raw = int(round(float(eeg_volts[ch]) / scale_v))
        raw = max(-0x800000, min(0x7FFFFF, raw))
        if raw < 0:
            raw += 0x1000000
        off = 2 + ch * 3
        buf[off] = (raw >> 16) & 0xFF
        buf[off + 1] = (raw >> 8) & 0xFF
        buf[off + 2] = raw & 0xFF
    struct.pack_into(">hhh", buf, 26, *aux_counts)
    buf[32] = 0xC0
    return bytes(buf)


class OpenBCICytonAdapter(BaseAcquisitionDevice):
    """AcquisitionDevice adapter for OpenBCI Cyton (8 ch) / Cyton+Daisy (16 ch)."""

    def __init__(
        self,
        serial_port: str | None = None,
        baudrate: int = 115200,
        tcp_host: str | None = None,
        tcp_port: int = 10996,
        daisy: bool = False,
        samples_per_block: int = 25,
        timeout_s: float = 2.0,
    ) -> None:
        """Configure an OpenBCI Cyton adapter over USB serial or TCP bridge.

        Args:
            serial_port: Serial device path (e.g., ``"COM3"`` or ``"/dev/ttyUSB0"``).
            baudrate: Serial baud rate (default ``115200``).
            tcp_host: Optional TCP host (alternative to ``serial_port``).
            tcp_port: TCP port (default ``10996``).
            daisy: ``True`` for 16-channel Cyton+Daisy (125 Hz), ``False`` for 8-ch (250 Hz).
            samples_per_block: Samples aggregated per :class:`SampleBlock`.
            timeout_s: I/O timeout in seconds.
        """
        super().__init__()
        self._serial_port = serial_port
        self._baudrate = baudrate
        self._tcp_host = tcp_host
        self._tcp_port = tcp_port
        self._daisy = daisy
        self._samples_per_block = samples_per_block
        self._timeout_s = timeout_s
        self._n_channels = 16 if daisy else 8
        self._sample_rate = 125 if daisy else 250
        self._io: Any = None
        self._is_socket = False
        self._seq = 0
        self._last_index: int | None = None
        self._dropped_total = 0

        default_names = ["Fp1", "Fp2", "C3", "C4", "P7", "P8", "O1", "O2"] + [
            f"Daisy{i + 1}" for i in range(8)
        ]
        ch_map = {
            i: ChannelInfo(
                id=i,
                name=default_names[i],
                kind="eeg",
                unit="V",
                supported_rates=(self._sample_rate,),
                supports_impedance=True,
            )
            for i in range(self._n_channels)
        }
        self._caps = DeviceCapabilities(
            vendor="OpenBCI",
            model="Cyton+Daisy" if daisy else "Cyton",
            channels=ch_map,
            supported_rates=(self._sample_rate,),
            supports_impedance=True,
            blocks_per_second=max(1, self._sample_rate // samples_per_block),
            serial=serial_port or f"{tcp_host}:{tcp_port}",
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return OpenBCI Cyton :class:`DeviceCapabilities`."""
        return self._caps

    def _write_cmd(self, cmd: bytes) -> None:
        """Send an ASCII command sequence to the OpenBCI board."""
        if self._io is None:
            raise DeviceConnectionError("OpenBCI transport is not connected")
        if self._is_socket:
            self._io.sendall(cmd)
        else:
            self._io.write(cmd)

    def _read_exact(self, nbytes: int) -> bytes:
        """Read exactly ``nbytes`` from serial or TCP transport."""
        if self._io is None:
            raise DeviceConnectionError("OpenBCI transport is not connected")
        buf = bytearray()
        while len(buf) < nbytes:
            chunk = self._io.recv(nbytes - len(buf)) if self._is_socket else self._io.read(nbytes - len(buf))
            if not chunk:
                raise DeviceConnectionError("OpenBCI stream ended unexpectedly")
            buf.extend(chunk)
        return bytes(buf)

    def connect(self) -> None:
        """Open the serial port or TCP socket to the OpenBCI Cyton board."""
        if self._tcp_host is not None:
            try:
                sock = socket.create_connection((self._tcp_host, self._tcp_port), timeout=self._timeout_s)
                sock.settimeout(self._timeout_s)
                self._io = sock
                self._is_socket = True
            except OSError as exc:
                raise DeviceConnectionError(f"OpenBCI TCP connect failed: {exc}") from exc
        elif self._serial_port is not None:
            try:
                import serial  # type: ignore[import-not-found]
            except ImportError as exc:
                raise DeviceConnectionError(
                    "pyserial is required for OpenBCI USB serial connections (pip install pyserial)"
                ) from exc
            try:
                self._io = serial.Serial(self._serial_port, self._baudrate, timeout=self._timeout_s)
                self._is_socket = False
            except Exception as exc:
                raise DeviceConnectionError(f"OpenBCI serial open failed: {exc}") from exc
        else:
            raise DeviceConnectionError("Specify either serial_port or tcp_host for OpenBCICytonAdapter")
        self._seq = 0

    def disconnect(self) -> None:
        """Send stop command (``s``) and close the OpenBCI transport."""
        self.stop_acquisition()
        if self._io is not None:
            try:
                self._io.close()
            except Exception:
                pass
            self._io = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Hardware sample rate is fixed by Cyton firmware (250 Hz / 125 Hz Daisy)."""

    def _start_hardware_stream(self) -> None:
        """Send ASCII ``b`` to begin OpenBCI binary streaming."""
        # The firmware restarts its sample counter at 0 on every ``b``.
        self._last_index = None
        self._dropped_total = 0
        self._write_cmd(b"b")

    def _stop_hardware_stream(self) -> None:
        """Send ASCII ``s`` to halt OpenBCI binary streaming."""
        if self._io is not None:
            try:
                self._write_cmd(b"s")
            except Exception:
                pass

    def _set_hardware_impedance(self, enable: bool) -> None:
        """Toggle ADS1299 lead-off impedance test current via ``z<ch>01Z`` / ``z<ch>00Z``."""
        flag = b"1" if enable else b"0"
        for ch in range(1, min(9, self._n_channels + 1)):
            self._write_cmd(b"z" + str(ch).encode("ascii") + b"0" + flag + b"Z")

    def _read_packet(self) -> tuple[int, np.ndarray]:
        """Read the next validly framed packet as ``(sample_num, eeg_8ch_volts)``.

        ``0xA0`` can also occur inside a payload, so when bytes were lost and the
        stop byte does not line up, the search resumes one byte further on.
        """
        buf = b""
        while True:
            start = buf.find(OPENBCI_START_BYTE)
            buf = buf[start:] if start >= 0 else b""
            if len(buf) < OPENBCI_PACKET_SIZE:
                buf += self._read_exact(OPENBCI_PACKET_SIZE - len(buf) if buf else 1)
                continue
            if 0xC0 <= buf[-1] <= 0xCF:
                sample_num, eeg8, _ = decode_openbci_packet(buf)
                return sample_num, eeg8
            buf = buf[1:]

    def _count_dropped(self, index: int, modulus: int) -> int:
        """Return how many samples are missing between the previous sample and ``index``.

        The counter wraps, so a loss of ``modulus`` or more consecutive samples
        (about one second) is under-reported by a multiple of ``modulus``.
        """
        last, self._last_index = self._last_index, index
        dropped = 0 if last is None else (index - last - 1) % modulus
        self._dropped_total += dropped
        return dropped

    def _read_sample(self) -> tuple[np.ndarray, int]:
        """Read one sample across all channels as ``(eeg_volts, samples_dropped_before_it)``."""
        if not self._daisy:
            sample_num, eeg8 = self._read_packet()
            return eeg8, self._count_dropped(sample_num, 256)

        daisy_num: int | None = None
        daisy8 = np.empty(0)
        while True:
            sample_num, eeg8 = self._read_packet()
            if sample_num % 2 == 0:
                if sample_num == daisy_num and self._last_index is None:
                    raise DeviceConfigurationError(
                        "OpenBCI stream repeats each sample number (Wi-Fi Shield framing); "
                        "Cyton+Daisy is only supported over the serial dongle protocol"
                    )
                daisy_num, daisy8 = sample_num, eeg8
            elif daisy_num == sample_num - 1:
                return np.concatenate((eeg8, daisy8)), self._count_dropped(sample_num // 2, 128)
            # Otherwise half of the pair was lost; the next complete pair counts it as dropped.

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read ``samples_per_block`` samples and assemble a :class:`SampleBlock`.

        Samples lost in transit are not filled in. ``metadata["dropped_samples"]``
        counts those missing from this block's time span, and
        ``metadata["dropped_samples_total"]`` those missing since streaming started.
        """
        active = [c for c in self._configs if c.enabled]
        mat = np.zeros((self._n_channels, self._samples_per_block), dtype=np.float64)
        dropped = 0
        for pt in range(self._samples_per_block):
            mat[:, pt], missing = self._read_sample()
            dropped += missing
        ch_data = {c.channel_id: mat[c.channel_id] for c in active if c.channel_id < self._n_channels}
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=self._sample_rate,
            channels=ch_data,
            metadata={"dropped_samples": dropped, "dropped_samples_total": self._dropped_total},
        )
