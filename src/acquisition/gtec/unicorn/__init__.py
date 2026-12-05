"""g.tec Unicorn Hybrid Black acquisition adapter."""

from .adapter import UnicornAdapter, UNICORN_FRAME_SIZE, UNICORN_SCALE_V, decode_unicorn_frame, encode_unicorn_frame

__all__ = ["UnicornAdapter", "UNICORN_FRAME_SIZE", "UNICORN_SCALE_V", "decode_unicorn_frame", "encode_unicorn_frame"]
