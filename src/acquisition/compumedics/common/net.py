"""Small socket helpers."""

import socket
import struct


def ip_to_u32(ip: str) -> int:
    """Pack a dotted IPv4 string as the device stores it: the four address
    bytes in network order, read back as a little-endian ``uint32``."""
    return struct.unpack("<I", socket.inet_aton(ip))[0]


def u32_to_ip(value: int) -> str:
    """Inverse of :func:`ip_to_u32`."""
    return socket.inet_ntoa(struct.pack("<I", value & 0xFFFFFFFF))


def broadcast_udp_socket(bind_port: int = 0, bind_addr: str = "") -> socket.socket:
    """UDP socket with SO_BROADCAST and SO_REUSEADDR, as both Compumedics
    config tools create them."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except OSError:
            pass
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind((bind_addr, bind_port))
    return s
