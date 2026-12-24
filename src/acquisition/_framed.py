"""Shared base class for devices that send one fixed-size binary frame per sample."""

from __future__ import annotations

import time
from abc import abstractmethod
from typing import Any, ClassVar

import numpy as np
from numpy.typing import NDArray

from ._io import ByteStream
from ._stream import SequenceCounter
from .interface import BaseAcquisitionDevice
from .types import ChannelConfig, DeviceConfigurationError, SampleBlock


class FramedStreamDevice(BaseAcquisitionDevice):
    """Base class for devices that send fixed-size binary frames over a serial port or a TCP bridge.

    It opens the link, finds the frame boundaries again after bytes were lost, counts lost frames and
    fills their place with ``NaN``, and keeps what it has read when a read times out.

    Subclasses set the class attributes and implement :meth:`_is_frame` and :meth:`_decode_row`.
    Channel IDs must be the column numbers of the decoded row. Optional hooks are
    :meth:`_apply_hardware_config`, :meth:`_start_hardware_stream`, and :meth:`_stop_hardware_stream`, to
    send commands to the device, and :meth:`_read_row`, if a sample is spread over several frames.
    """

    #: Frame length in bytes.
    FRAME_SIZE: ClassVar[int]
    #: Number of distinct values of the frame counter.
    COUNTER_MODULUS: ClassVar[int]

    def __init__(
        self,
        label: str,
        *,
        sample_rate: float,
        samples_per_block: int,
        serial_port: str | None,
        baudrate: int,
        host: str | None,
        port: int,
        timeout_s: float,
    ) -> None:
        """Store the connection and block settings.

        Args:
            label: Human-readable device label for error messages.
            sample_rate: Rate in Hz at which the device samples.
            samples_per_block: Samples per channel in one :class:`SampleBlock`.
            serial_port: Serial device path (e.g., ``"COM3"`` or ``"/dev/ttyUSB0"``).
            baudrate: Serial baud rate.
            host: TCP host of a serial bridge; takes precedence over ``serial_port``.
            port: TCP port number.
            timeout_s: Longest time to wait for the connection, and for a reply to a command, in seconds.

        Raises:
            DeviceConfigurationError: If ``samples_per_block`` or ``sample_rate`` is not positive.
        """
        super().__init__()
        if samples_per_block < 1 or sample_rate <= 0:
            raise DeviceConfigurationError(f"{label}: samples_per_block and sample_rate must be positive")
        self._label = label
        self._sample_rate = sample_rate
        self._samples_per_block = samples_per_block
        self._endpoint: dict[str, Any] = {
            "serial_port": serial_port,
            "baudrate": baudrate,
            "host": host,
            "port": port,
            "timeout_s": timeout_s,
        }
        self._timeout_s = timeout_s
        self._link: ByteStream | None = None
        # A gap of more than a minute in a wide counter means that the device restarted.
        self._counter = SequenceCounter(self.COUNTER_MODULUS, max_gap=int(60 * sample_rate))
        self._rows: list[NDArray[np.float64] | None] = []

    @property
    def _stream(self) -> ByteStream:
        """The open connection to the device."""
        if self._link is None:
            raise ConnectionError(f"{self._label} is not connected")
        return self._link

    def _open_hardware(self) -> None:
        """Open the serial port or TCP connection."""
        self._link = ByteStream.open(self._label, **self._endpoint)

    def _close_hardware(self) -> None:
        """Close the connection."""
        link, self._link = self._link, None
        if link is not None:
            link.close()

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """Do nothing, because most of these devices have fixed settings."""

    def _start_hardware_stream(self) -> None:
        """Discard everything received before now; extend this to also send a start command."""
        self._counter.reset()
        self._rows.clear()
        self._stream.discard_input()

    @abstractmethod
    def _is_frame(self, data: bytes) -> bool:
        """Tell whether ``data``, which is :attr:`FRAME_SIZE` bytes long, is a valid frame."""

    @abstractmethod
    def _decode_row(self, frame: bytes) -> tuple[int, NDArray[np.float64]]:
        """Decode a valid frame.

        Returns:
            Frame counter, and one value for each channel in the units of :attr:`ChannelInfo.unit`.
        """

    def _read_row(self, deadline: float) -> tuple[int, NDArray[np.float64]]:
        """Read the next sample of all channels.

        Args:
            deadline: Latest time to return, on the clock of ``time.monotonic()``.

        Returns:
            Counter value and one value for each channel, as from :meth:`_decode_row`.
        """
        return self._decode_row(self._stream.read_frame(self.FRAME_SIZE, self._is_frame, deadline))

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Read ``samples_per_block`` samples, with ``NaN`` in the place of lost ones."""
        deadline = time.monotonic() + timeout_s
        while len(self._rows) < self._samples_per_block:
            number, row = self._read_row(deadline)
            self._rows.extend([None] * self._counter.advance(number))
            self._rows.append(row)
        rows = self._rows[: self._samples_per_block]
        del self._rows[: self._samples_per_block]
        filler = np.full(len(self.capabilities.channels), np.nan)
        matrix = np.stack([filler if row is None else row for row in rows])
        return self._make_block(
            {cfg.channel_id: matrix[:, cfg.channel_id] for cfg in self._configs},
            self._sample_rate,
            len(rows),
            dropped=sum(row is None for row in rows),
        )
