"""Vendor-agnostic PSG calibration, real-time DSP, event detection, EDF & HTML reports."""

from .calibration import (
    Calibration,
    LinearScaleCalibration,
    OxStatusCalibration,
    PolynomialCalibration,
    PulseCalibration,
    SpO2Calibration,
    StepCalibration,
    XLinkCalibration,
    parse_calibration_xml,
)
from .dsp import (
    EEG_BANDS,
    EpochSummary,
    PSGAnalysisReport,
    RealtimeIIRFilter,
    RespiratoryEvent,
    analyze_psg_recording,
    compute_band_powers,
    compute_impedance_fft,
    count_spo2_desaturations,
    detect_respiratory_events,
)
from .edf import write_edf
from .events import (
    ArousalEvent,
    CardiacEvent,
    CardiacSummary,
    LimbMovementEvent,
    analyze_cardiac,
    detect_arousals,
    detect_limb_movements,
    detect_r_peaks,
)
from .html_report import export_report_html
from .montages import build_standard_psg_montage
from .recording import save_recording
from .sleep import SleepStats, compute_sleep_stats, estimate_hypnogram_from_bands
from .storage import export_epochs_csv, export_report_json

__all__ = [
    "ArousalEvent",
    "Calibration",
    "CardiacEvent",
    "CardiacSummary",
    "EEG_BANDS",
    "EpochSummary",
    "LimbMovementEvent",
    "LinearScaleCalibration",
    "OxStatusCalibration",
    "PSGAnalysisReport",
    "PolynomialCalibration",
    "PulseCalibration",
    "RealtimeIIRFilter",
    "RespiratoryEvent",
    "SleepStats",
    "SpO2Calibration",
    "StepCalibration",
    "XLinkCalibration",
    "analyze_cardiac",
    "analyze_psg_recording",
    "build_standard_psg_montage",
    "compute_band_powers",
    "compute_impedance_fft",
    "compute_sleep_stats",
    "count_spo2_desaturations",
    "detect_arousals",
    "detect_limb_movements",
    "detect_r_peaks",
    "detect_respiratory_events",
    "estimate_hypnogram_from_bands",
    "export_epochs_csv",
    "export_report_json",
    "export_report_html",
    "parse_calibration_xml",
    "save_recording",
    "write_edf",
]
