"""Device-independent PSG montage builder using semantic channel names."""

from __future__ import annotations

from acquisition.types import ChannelConfig, DeviceCapabilities

# Desired PSG channels expressed semantically: (candidate_names, desired_rate, hp, lp, notch)
_STANDARD_PSG_SPEC: list[tuple[tuple[str, ...], int, float, float | None, float | None]] = [
    (("Fp1",), 256, 0.3, 35.0, 50.0),
    (("Fp2",), 256, 0.3, 35.0, 50.0),
    (("C3",), 256, 0.3, 35.0, 50.0),
    (("C4",), 256, 0.3, 35.0, 50.0),
    (("O1",), 256, 0.3, 35.0, 50.0),
    (("O2",), 256, 0.3, 35.0, 50.0),
    (("E1", "EOG1", "LOC"), 256, 0.3, 35.0, 50.0),
    (("E2", "EOG2", "ROC"), 256, 0.3, 35.0, 50.0),
    (("Pressure", "Nasal Pressure"), 64, 0.05, 15.0, None),
    (("Airflow", "Flow", "Thermistor"), 64, 0.05, 15.0, None),
    (("Position", "Body Position"), 16, 0.0, None, None),
    (("SpO2", "SaO2"), 16, 0.0, None, None),
    (("Pulse", "HR", "Pulse Rate"), 16, 0.0, None, None),
    (("Ox Status", "Oximeter Status"), 16, 0.0, None, None),
    (("ECG", "EKG"), 256, 0.5, 70.0, 50.0),
    (("Leg EMG", "L Leg", "R Leg", "Leg", "LAT", "RAT"), 256, 10.0, 100.0, 50.0),
]


def _pick_rate(supported: tuple[int, ...], desired: int) -> int:
    """Select the smallest supported positive rate ``>= desired`` (or highest available)."""
    positive = sorted(r for r in supported if r > 0)
    if not positive:
        return desired
    if desired in positive:
        return desired
    ge = [r for r in positive if r >= desired]
    return ge[0] if ge else positive[-1]


def build_standard_psg_montage(capabilities: DeviceCapabilities) -> list[ChannelConfig]:
    """Resolve a standard clinical PSG montage against any device's capabilities.

    Matches channels by semantic name (case-insensitive) and adapts sampling rates
    to each channel's supported rates. Falls back to enabling the first available
    channels if a third-party device uses custom naming.
    """
    configs: list[ChannelConfig] = []
    used_ids: set[int] = set()

    for aliases, desired_rate, hp, lp, notch in _STANDARD_PSG_SPEC:
        for alias in aliases:
            info = capabilities.find_channel(alias)
            if info is not None and info.id not in used_ids:
                used_ids.add(info.id)
                rate = _pick_rate(info.supported_rates, desired_rate)
                configs.append(
                    ChannelConfig(
                        channel_id=info.id,
                        name=info.name,
                        sample_rate=rate,
                        hp_filter=hp,
                        lp_filter=lp,
                        notch_hz=notch,
                    )
                )
                break

    if not configs:
        for info in list(capabilities.channels.values())[:8]:
            rate = _pick_rate(info.supported_rates, 256)
            configs.append(
                ChannelConfig(
                    channel_id=info.id,
                    name=info.name,
                    sample_rate=rate,
                    hp_filter=0.3 if info.kind == "eeg" else 0.0,
                    lp_filter=35.0 if info.kind == "eeg" else None,
                )
            )
    return configs
