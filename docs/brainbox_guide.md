# Brainbox — Library Architecture, API & Usage Guide

> **Product:** Brainbox (`Python >= 3.9`, optional `numpy`, `scipy`, `pyserial`, `pylsl`, `brainflow`, `bleak`, `pyusb`)  
> **Packages:** `src/acquisition/` (including `src/acquisition/{vendor}/{device}/`), `src/psg/`  
> **Purpose:** Vendor- and model-agnostic Python platform for physiological signal acquisition (PSG/EEG/ExG), real-time DSP, automated assistive sleep analysis, EDF export, and HTML reporting.

---

## 1. Architecture & Component Overview

Brainbox cleanly separates the universal CLI, vendor-agnostic acquisition interface, `{vendor}/{device}` hardware packages, and clinical PSG DSP/reporting:

```mermaid
flowchart LR
    subgraph App["Application & CLI Layer"]
        CLI["brainbox CLI (acquisition.cli)"]
        EX["examples/psg_capture_analyze.py"]
        USER["User Python Script"]
    end

    subgraph Acq["src/acquisition/ (Vendor-Agnostic Core)"]
        REG["DeviceRegistry (brainbox.drivers)"]
        IFACE["AcquisitionDevice / BaseAcquisitionDevice"]
        TYPES["DeviceCapabilities, ChannelConfig, SampleBlock"]
    end

    subgraph Vendors["src/acquisition/{vendor}/{device}/ (17 Built-In Drivers)"]
        SIM["simulator/psg"]
        CMP["compumedics/{grael,siesta,eseries,neuvo,nuamps,synamps}"]
        NET["brainvision/rda & biosemi/activetwo"]
        SER["openbci/cyton, gtec/unicorn, plux/bitalino, mentalab/explore, interaxon/muse, freeeeg/freeeeg32"]
        UNI["lsl/inlet & brainflow/board"]
    end

    subgraph PSG["src/psg/ (Vendor-Agnostic DSP & Reporting)"]
        MONT["build_standard_psg_montage()"]
        CAL["Calibration Hierarchy"]
        DSP["RealtimeIIRFilter, FFT Impedance, analyze_psg_recording()"]
        EVT["SleepStats, Arousals, Cardiac/HRV, PLM"]
        OUT["NPZ/JSON, EDF Writer, HTML SVG Report"]
    end

    CLI --> REG
    EX --> REG
    USER --> REG
    REG --> IFACE
    IFACE --> TYPES
    IFACE --> SIM
    IFACE --> CMP
    IFACE --> NET
    IFACE --> SER
    IFACE --> UNI
    CLI --> MONT
    IFACE --> CAL
    IFACE --> DSP
    DSP --> EVT
    CLI --> OUT
```

---

## 2. Directory Convention (`src/acquisition/{vendor}/{device}/`)

Every driver registered under key `<vendor>/<device>` lives at `src/acquisition/<vendor>/<device>/`:

```text
src/
├── acquisition/
│   ├── __init__.py          # Public API & built-in driver registration
│   ├── _builtin.py          # Registers all 17 built-in {vendor}/{device} drivers
│   ├── _io.py               # Shared serial/TCP stream helpers
│   ├── cli.py               # Universal `brainbox` CLI (drivers, info, impedance, capture)
│   ├── interface.py         # AcquisitionDevice ABC & BaseAcquisitionDevice
│   ├── registry.py          # DeviceRegistry & entry-point discovery
│   ├── types.py             # Strongly typed domain models & exceptions
│   ├── py.typed             # PEP 561 typing marker
│   ├── biosemi/activetwo/
│   ├── brainflow/board/
│   ├── brainvision/rda/
│   ├── compumedics/{eseries,grael,neuvo,nuamps,siesta,synamps}/
│   ├── freeeeg/freeeeg32/
│   ├── gtec/unicorn/
│   ├── interaxon/muse/
│   ├── lsl/inlet/
│   ├── mentalab/explore/
│   ├── openbci/cyton/
│   ├── plux/bitalino/
│   └── simulator/psg/
└── psg/
    ├── __init__.py
    ├── calibration.py       # Linear, Polynomial, Step, XLink, SpO2, Pulse, OxStatus
    ├── dsp.py               # RealtimeIIRFilter, FFT impedance, Welch PSD, AHI, ODI
    ├── edf.py               # Pure-Python 16-bit EDF writer
    ├── events.py            # Cortical arousals, ECG R-peaks/HRV/brady-tachy, LM/PLM
    ├── html_report.py       # Self-contained HTML report with inline SVG hypnogram
    ├── montages.py          # Semantic channel montage resolver
    ├── sleep.py             # Assistive 30s hypnogram & AASM SleepStats
    ├── storage.py           # NPZ + JSON recording & CSV/JSON report export
    └── py.typed
```

---

## 3. Capture, Impedance & PSG Analysis Lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant App as Brainbox CLI / App
    participant Reg as DeviceRegistry
    participant Dev as AcquisitionDevice
    participant PSG as psg (DSP / Events / EDF / HTML)

    App->>Reg: create_device("vendor/device", **kwargs)
    Reg-->>App: AcquisitionDevice instance
    App->>Dev: with dev: (connect)
    App->>PSG: build_standard_psg_montage(dev.capabilities)
    PSG-->>App: list[ChannelConfig]
    App->>Dev: configure(montage, calibrations)

    opt Pre-capture Impedance Check
        App->>Dev: measure_impedance(num_blocks=16)
        Dev->>PSG: compute_impedance_fft(raw_blocks, fs, 16 Hz)
        Dev-->>App: dict[channel_name, ohms]
    end

    App->>Dev: start_acquisition()
    loop stream_blocks()
        Dev-->>App: Filtered & calibrated SampleBlock
    end
    App->>Dev: stop_acquisition()

    App->>PSG: write_edf() & save_recording()
    App->>PSG: analyze_psg_recording(eeg, airflow, spo2, pulse, position, ecg, leg_emg)
    PSG-->>App: PSGAnalysisReport (SleepStats, AHI, ODI3/4, Arousals, Cardiac/HRV, PLM)
    App->>PSG: export_report_json(), export_epochs_csv(), export_report_html()
```

---

## 4. Universal CLI Reference (`acquisition.cli`)

| Command | Description |
|---|---|
| `brainbox drivers` | List all registered `{vendor}/{device}` drivers. |
| `brainbox info --driver <key> [--host ... --port ... --serial-port ... --opt K=V]` | Display device capabilities and channel table. |
| `brainbox impedance --driver <key> [--blocks 16]` | Run electrode impedance check on any impedance-capable device. |
| `brainbox capture --driver <key> [--duration 90 --out ./output/session --skip-impedance]` | Capture, filter, analyze, and export `.npz`, `.json`, `.edf`, `_report.json`, `_epochs.csv`, and `_report.html`. |
