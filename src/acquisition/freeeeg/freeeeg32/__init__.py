"""FreeEEG32 32-channel EEG acquisition adapter."""

from .adapter import FreeEEG32Adapter, FREEEEG32_FRAME_SIZE, FREEEEG32_SCALE_V, decode_freeeeg32_frame, encode_freeeeg32_frame

__all__ = ["FreeEEG32Adapter", "FREEEEG32_FRAME_SIZE", "FREEEEG32_SCALE_V", "decode_freeeeg32_frame", "encode_freeeeg32_frame"]
