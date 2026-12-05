"""Universal BrainFlow board acquisition adapter."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from typing import Any

import numpy as np

from ...interface import BaseAcquisitionDevice
from ...types import (
    ChannelConfig,
    ChannelInfo,
    DeviceCapabilities,
    DeviceConnectionError,
    DeviceTimeoutError,
    SampleBlock,
)


class BrainFlowAdapter(BaseAcquisitionDevice):
    """Universal AcquisitionDevice adapter for any BrainFlow-supported biosensing board."""

    def __init__(
        self,
        board_id: int = -1,
        serial_port: str = "",
        ip_address: str = "",
        ip_port: int = 0,
        chunk_samples: int = 32,
        board: Any = None,
        sample_rate: int = 250,
        channel_names: list[str] | None = None,
    ) -> None:
        """Configure a BrainFlow board adapter.

        Args:
            board_id: BrainFlow ``BoardIds`` integer (default ``-1`` = Synthetic Board).
            serial_port: Optional serial port for USB/Bluetooth boards.
            ip_address: Optional IP address for Wi-Fi/Ethernet boards.
            ip_port: Optional IP port.
            chunk_samples: Number of samples pulled per :class:`SampleBlock`.
            board: Optional pre-built ``BoardShim`` (or mock) for testing.
            sample_rate: Fallback sampling rate when using an injected mock board.
            channel_names: Optional explicit channel names when using a mock board.
        """
        super().__init__()
        self._board_id = board_id
        self._serial_port = serial_port
        self._ip_address = ip_address
        self._ip_port = ip_port
        self._chunk_samples = chunk_samples
        self._board = board
        self._owns_board = board is None
        self._sample_rate = sample_rate
        self._explicit_names = channel_names
        self._eeg_indices: list[int] = []
        self._seq = 0
        self._caps = DeviceCapabilities(
            vendor="BrainFlow",
            model=f"Board-{board_id}",
            channels={},
            supported_rates=(sample_rate,),
            supports_impedance=False,
            blocks_per_second=max(1, sample_rate // chunk_samples),
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return capabilities discovered from the BrainFlow board descriptor."""
        return self._caps

    def connect(self) -> None:
        """Prepare the BrainFlow session and build channel capabilities."""
        if self._board is None:
            try:
                from brainflow.board_shim import BoardShim, BrainFlowInputParams  # type: ignore[import-not-found]
            except ImportError as exc:
                raise DeviceConnectionError(
                    "brainflow is required for BrainFlowAdapter (pip install brainflow)"
                ) from exc
            params = BrainFlowInputParams()
            params.serial_port = self._serial_port
            params.ip_address = self._ip_address
            params.ip_port = self._ip_port
            self._board = BoardShim(self._board_id, params)
            self._board.prepare_session()
            self._sample_rate = int(BoardShim.get_sampling_rate(self._board_id))
            self._eeg_indices = list(BoardShim.get_eeg_channels(self._board_id))
            names = list(BoardShim.get_eeg_names(self._board_id))
        else:
            if hasattr(self._board, "prepare_session"):
                self._board.prepare_session()
            names = self._explicit_names or [f"Ch{i + 1}" for i in range(8)]
            self._eeg_indices = list(range(len(names)))

        ch_map = {
            idx: ChannelInfo(idx, names[idx] if idx < len(names) else f"Ch{idx + 1}", "eeg", "V", (self._sample_rate,))
            for idx in range(len(self._eeg_indices))
        }
        self._caps = DeviceCapabilities(
            vendor="BrainFlow",
            model=f"Board-{self._board_id}",
            channels=ch_map,
            supported_rates=(self._sample_rate,),
            supports_impedance=False,
            blocks_per_second=max(1, self._sample_rate // self._chunk_samples),
        )
        self._seq = 0

    def disconnect(self) -> None:
        """Stop streaming and release the BrainFlow session."""
        self.stop_acquisition()
        if self._board is not None and self._owns_board:
            try:
                self._board.release_session()
            except Exception:
                pass
            self._board = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """BrainFlow channel selection is applied when slicing board rows."""

    def _start_hardware_stream(self) -> None:
        """Start the BrainFlow internal ring buffer stream."""
        if self._board is None:
            raise DeviceConnectionError("BrainFlow board is not connected")
        self._board.start_stream()

    def _stop_hardware_stream(self) -> None:
        """Stop the BrainFlow internal ring buffer stream."""
        if self._board is not None:
            try:
                self._board.stop_stream()
            except Exception:
                pass

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Pull ``chunk_samples`` from BrainFlow and map EEG rows into a :class:`SampleBlock`."""
        if self._board is None:
            raise DeviceConnectionError("BrainFlow board is not connected")
        data = np.asarray(self._board.get_board_data(self._chunk_samples), dtype=np.float64)
        if data.size == 0 or data.shape[1] == 0:
            raise DeviceTimeoutError("BrainFlow returned an empty data chunk")
        active = [c for c in self._configs if c.enabled]
        ch_data: dict[int, np.ndarray] = {}
        for cfg in active:
            if cfg.channel_id < len(self._eeg_indices):
                row = self._eeg_indices[cfg.channel_id]
                # BrainFlow returns EEG in microvolts -> convert to Volts
                ch_data[cfg.channel_id] = data[row] * 1e-6
        self._seq += 1
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=time.monotonic(),
            sample_rate=self._sample_rate,
            channels=ch_data,
        )
