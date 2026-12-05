"""Universal Lab Streaming Layer (LSL) inlet acquisition adapter."""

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


def _parse_lsl_channel_xml(xml_str: str, n_channels: int, sample_rate: int) -> dict[int, ChannelInfo]:
    """Extract channel names, units, and types from an LSL StreamInfo XML document."""
    ch_map: dict[int, ChannelInfo] = {}
    if xml_str:
        try:
            root = ET.fromstring(xml_str)
            nodes = root.findall(".//channels/channel")
            for idx, node in enumerate(nodes[:n_channels]):
                label = node.findtext("label") or f"Ch{idx + 1}"
                unit = node.findtext("unit") or "V"
                kind = (node.findtext("type") or "eeg").lower()
                ch_map[idx] = ChannelInfo(idx, label, kind, unit, (sample_rate,))
        except ET.ParseError:
            pass
    for idx in range(n_channels):
        if idx not in ch_map:
            ch_map[idx] = ChannelInfo(idx, f"Ch{idx + 1}", "eeg", "V", (sample_rate,))
    return ch_map


class LSLInletAdapter(BaseAcquisitionDevice):
    """Universal AcquisitionDevice adapter for any Lab Streaming Layer (LSL) outlet."""

    def __init__(
        self,
        stream_name: str | None = None,
        stream_type: str = "EEG",
        resolve_timeout_s: float = 5.0,
        chunk_samples: int = 32,
        inlet: Any = None,
    ) -> None:
        """Configure an LSL inlet adapter.

        Args:
            stream_name: Optional LSL stream name to match (preferred over ``stream_type``).
            stream_type: LSL stream type to resolve when ``stream_name`` is omitted.
            resolve_timeout_s: Seconds to wait when resolving an LSL stream.
            chunk_samples: Maximum samples pulled per :meth:`_read_raw_block` call.
            inlet: Optional pre-built ``pylsl.StreamInlet`` (or mock) for testing.
        """
        super().__init__()
        self._stream_name = stream_name
        self._stream_type = stream_type
        self._resolve_timeout_s = resolve_timeout_s
        self._chunk_samples = chunk_samples
        self._inlet = inlet
        self._owns_inlet = inlet is None
        self._seq = 0
        self._sample_rate = 256
        self._caps = DeviceCapabilities(
            vendor="LSL",
            model=stream_name or stream_type,
            channels={},
            supported_rates=(256,),
            supports_impedance=False,
            blocks_per_second=16,
        )

    @property
    def capabilities(self) -> DeviceCapabilities:
        """Return capabilities discovered from the resolved LSL StreamInfo."""
        return self._caps

    def connect(self) -> None:
        """Resolve the target LSL stream and populate :attr:`capabilities`."""
        if self._inlet is None:
            try:
                import pylsl  # type: ignore[import-not-found]
            except ImportError as exc:
                raise DeviceConnectionError(
                    "pylsl is required for LSLInletAdapter (pip install pylsl)"
                ) from exc
            prop, val = ("name", self._stream_name) if self._stream_name else ("type", self._stream_type)
            streams = pylsl.resolve_byprop(prop, val, timeout=self._resolve_timeout_s)
            if not streams:
                raise DeviceConnectionError(f"No LSL stream found matching {prop}={val!r}")
            self._inlet = pylsl.StreamInlet(streams[0])

        info = self._inlet.info()
        n_ch = int(info.channel_count())
        fs = max(1, int(round(float(info.nominal_srate()))))
        xml_str = info.as_xml() if hasattr(info, "as_xml") else ""
        ch_map = _parse_lsl_channel_xml(xml_str, n_ch, fs)
        self._sample_rate = fs
        self._caps = DeviceCapabilities(
            vendor="LSL",
            model=str(info.name()),
            channels=ch_map,
            supported_rates=(fs,),
            supports_impedance=False,
            blocks_per_second=max(1, fs // self._chunk_samples),
            serial=str(info.source_id()) if hasattr(info, "source_id") else "",
        )
        self._seq = 0

    def disconnect(self) -> None:
        """Close the LSL inlet stream."""
        self.stop_acquisition()
        if self._inlet is not None and self._owns_inlet:
            try:
                self._inlet.close_stream()
            except Exception:
                pass
            self._inlet = None

    def _apply_hardware_config(self, channels: list[ChannelConfig]) -> None:
        """LSL streams are configured at the upstream outlet."""

    def _read_raw_block(self, timeout_s: float) -> SampleBlock:
        """Pull the next chunk of samples from the LSL inlet."""
        if self._inlet is None:
            raise DeviceConnectionError("LSL inlet is not connected")
        samples, timestamps = self._inlet.pull_chunk(timeout=timeout_s, max_samples=self._chunk_samples)
        if not samples:
            raise DeviceTimeoutError("Timed out waiting for LSL chunk")
        mat = np.asarray(samples, dtype=np.float64).T  # shape: (n_ch, n_pts)
        active = [c for c in self._configs if c.enabled]
        ch_data = {c.channel_id: mat[c.channel_id] for c in active if c.channel_id < mat.shape[0]}
        self._seq += 1
        ts = float(timestamps[0]) if timestamps else time.monotonic()
        return SampleBlock(
            sequence=self._seq,
            timestamp_s=ts,
            sample_rate=self._sample_rate,
            channels=ch_data,
        )


