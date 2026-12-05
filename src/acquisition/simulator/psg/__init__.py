"""Hardware-free synthetic PSG acquisition adapter."""

from .adapter import SimulatedPSGAdapter, BLOCKS_PER_SECOND

__all__ = ["SimulatedPSGAdapter", "BLOCKS_PER_SECOND"]
