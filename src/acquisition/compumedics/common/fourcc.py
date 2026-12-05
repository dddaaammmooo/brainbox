"""Four-character command codes.

Compumedics protocols identify commands with four-character codes such as
``'DSts'``. The characters are packed big-endian into a ``uint32``
(``'D'<<24 | 'S'<<16 | 't'<<8 | 's'``), which is then sent little-endian, so
the bytes on the wire appear reversed (``b"stSD"``).
"""


def fourcc(name: str) -> int:
    """Return the ``uint32`` value of the four-character code ``name``."""
    raw = name.encode("ascii")
    if len(raw) != 4:
        raise ValueError(f"FourCC must be 4 ASCII characters, got {name!r}")
    return int.from_bytes(raw, "big")


def fourcc_str(value: int) -> str:
    """Inverse of :func:`fourcc`; non-printable values are shown as hex."""
    raw = (value & 0xFFFFFFFF).to_bytes(4, "big")
    if all(32 <= b < 127 for b in raw):
        return raw.decode("ascii")
    return f"0x{value & 0xFFFFFFFF:08X}"
