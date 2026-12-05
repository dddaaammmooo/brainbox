"""Interaxon Muse 2 / Muse S acquisition adapter."""

from .adapter import MuseAdapter, MUSE_PACKET_SIZE, MUSE_LSB_VOLTS, decode_muse_eeg_packet, encode_muse_eeg_packet

__all__ = ["MuseAdapter", "MUSE_PACKET_SIZE", "MUSE_LSB_VOLTS", "decode_muse_eeg_packet", "encode_muse_eeg_packet"]
