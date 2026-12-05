"""Vendor-agnostic signal calibration models for PSG and EEG channels."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np
from numpy.typing import NDArray


class Calibration(ABC):
    """Abstract base calibration transform."""

    @abstractmethod
    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Apply calibration transform to a 1D array of samples."""


@dataclass(frozen=True)
class LinearScaleCalibration(Calibration):
    """Simple multiplicative gain: ``x * scale``."""

    scale: float = 1.0

    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Scale ``samples`` linearly by :attr:`scale`."""
        return np.asarray(samples, dtype=np.float64) * self.scale


@dataclass(frozen=True)
class PolynomialCalibration(Calibration):
    """Polynomial calibration: ``c[0] + c[1]*x + c[2]*x^2 + ...``."""

    coefficients: tuple[float, ...]

    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Evaluate the polynomial at each sample using Horner's method."""
        x = np.asarray(samples, dtype=np.float64)
        if not self.coefficients:
            return x.copy()
        result = np.full_like(x, self.coefficients[-1], dtype=np.float64)
        for coeff in reversed(self.coefficients[:-1]):
            result = result * x + coeff
        return result


@dataclass(frozen=True)
class StepCalibration(Calibration):
    """Threshold-binned discrete step calibration."""

    thresholds: tuple[float, ...]

    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Map continuous ``samples`` into discrete step indices via :attr:`thresholds`."""
        x = np.asarray(samples, dtype=np.float64)
        return np.searchsorted(self.thresholds, x, side="right").astype(np.float64)


@dataclass(frozen=True)
class XLinkCalibration(Calibration):
    """Affine scaling: ``(x - offset) * scale``."""

    offset: float = 0.0
    scale: float = 1.0

    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Apply affine ``(samples - offset) * scale`` scaling."""
        return (np.asarray(samples, dtype=np.float64) - self.offset) * self.scale


@dataclass(frozen=True)
class SpO2Calibration(Calibration):
    """Oximeter SpO2 range clamping and scaling."""

    max_valid: float = 100.0
    scale: float = 1.0

    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Clamp SpO2 values above :attr:`max_valid` to ``0.0`` and scale valid values."""
        x = np.asarray(samples, dtype=np.float64)
        return np.where(x <= self.max_valid, x * self.scale, 0.0)


@dataclass(frozen=True)
class PulseCalibration(Calibration):
    """Pulse rate sentinel filtering."""

    invalid_sentinel: float = 255.0

    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Replace invalid sentinel pulse readings with ``0.0``."""
        x = np.asarray(samples, dtype=np.float64)
        return np.where(x == self.invalid_sentinel, 0.0, x)


@dataclass(frozen=True)
class OxStatusCalibration(Calibration):
    """Oximeter quality status mapping."""

    poor_threshold: float = 0.0
    invalid_sentinel: float = 255.0

    def apply(self, samples: NDArray[np.float64]) -> NDArray[np.float64]:
        """Map raw oximeter status readings to ``0.0`` (poor/invalid) or ``1.0`` (good)."""
        x = np.asarray(samples, dtype=np.float64)
        return np.where(
            x == self.invalid_sentinel,
            0.0,
            np.where(x <= self.poor_threshold, 0.0, 1.0),
        )


def parse_calibration_xml(xml_text: str) -> PolynomialCalibration:
    """Parse ``<CALIBRATION><ORDER>...</ORDER><POINT><VALUE>...</VALUE></POINT></CALIBRATION>``."""
    root = ET.fromstring(xml_text)
    cal_node = root if root.tag == "CALIBRATION" else root.find("./CALIBRATION")
    if cal_node is None:
        return PolynomialCalibration((0.0, 1.0))
    values: list[float] = []
    for pt in cal_node.findall("./POINT"):
        val_text = pt.findtext("VALUE")
        if val_text is not None:
            values.append(float(val_text.replace(",", ".")))
    return PolynomialCalibration(tuple(values) if values else (0.0, 1.0))
