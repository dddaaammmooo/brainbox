# Brainbox

**Brainbox** is a vendor- and model-agnostic Python platform for physiological signal acquisition (PSG/EEG/ExG), real-time DSP filtering, automated assistive sleep analysis, EDF export, and clinical HTML reporting—with a consistent `src/acquisition/{vendor}/{device}/` plugin architecture and universal CLI.

## Architecture

* **`src/acquisition/`** — Vendor-agnostic hardware interface (`AcquisitionDevice`, `BaseAcquisitionDevice`), strongly typed domain models (`DeviceCapabilities`, `ChannelInfo`, `ChannelConfig`, `SampleBlock`), plugin registry (`create_device`, `register_driver`, `list_drivers`, entry-point group `brainbox.drivers`), and universal CLI (`acquisition.cli`).
* **`src/acquisition/{vendor}/{device}/`** — Every built-in driver follows a strict 1:1 `{vendor}/{device}` package convention (`adapter.py` + `__init__.py`).
* **`src/psg/`** — Hardware-independent calibration, stateful real-time SOS Butterworth/notch filtering (`RealtimeIIRFilter`), FFT electrode impedance (`compute_impedance_fft`), assistive 30s sleep staging & sleep architecture (`SleepStats`), cortical arousal detection, ECG R-peak/HRV/brady-tachycardia analysis, limb movement/PLM detection, respiratory AHI & SpO2 ODI 3%/4%/T90/T88 metrics, standard 16-bit **EDF** export, and self-contained **HTML** reports with inline SVG hypnograms.

### Registered Drivers (17 Built-In)

| Driver Key | Package Path | Hardware / Standard | Transport |
|---|---|---|---|
| `simulator/psg` | `acquisition.simulator.psg` | Built-in Synthetic PSG Simulator | In-process (hardware-free) |
| `compumedics/grael` | `acquisition.compumedics.grael` | Compumedics Grael PSG / EEG | UDP 5710 beacons, UDP 5705 cmd, TCP 5707 stream |
| `compumedics/siesta` | `acquisition.compumedics.siesta` | Compumedics Siesta / SynAmps Wireless | UDP (port 5709), IR serial configuration |
| `compumedics/eseries` | `acquisition.compumedics.eseries` | Compumedics E-Series | UDP multicast (`234.5.6.7/8`, `234.6.x.y`) |
| `compumedics/neuvo` | `acquisition.compumedics.neuvo` | Compumedics Neuvo | TCP 4567, multicast `234.0.0.1:5813` |
| `compumedics/nuamps` | `acquisition.compumedics.nuamps` | Compumedics NuAmps / ScanLT | USB `0B6E:1B8B` (40 ch @ 1 kHz) |
| `compumedics/synamps` | `acquisition.compumedics.synamps` | Compumedics SynAmps2 / RT | USB `0B6E:0006` (70-slot headbox) |
| `brainvision/rda` | `acquisition.brainvision.rda` | Brain Products (BrainAmp / actiCHamp / LiveAmp) | BrainVision RDA TCP (`51234`, pure stdlib) |
| `biosemi/activetwo` | `acquisition.biosemi.activetwo` | BioSemi ActiveTwo | ActiView TCP (`778`, 24/32-bit LE, pure stdlib) |
| `openbci/cyton` | `acquisition.openbci.cyton` | OpenBCI Cyton (8 ch) / Cyton+Daisy (16 ch) | USB serial (`pyserial`) or TCP (`10996`) |
| `gtec/unicorn` | `acquisition.gtec.unicorn` | g.tec Unicorn Hybrid Black | 45-byte serial-over-Bluetooth / TCP |
| `plux/bitalino` | `acquisition.plux.bitalino` | PLUX BITalino | 8-byte CRC4 Bluetooth serial / TCP |
| `mentalab/explore` | `acquisition.mentalab.explore` | Mentalab Explore (4/8/32 ch) | Fletcher-tailed 24-bit ExG serial / TCP |
| `interaxon/muse` | `acquisition.interaxon.muse` | Interaxon Muse 2 / Muse S | 20-byte 12-bit packed BLE EEG (`bleak`) |
| `freeeeg/freeeeg32` | `acquisition.freeeeg.freeeeg32` | FreeEEG32 (32 ch open hardware) | 99-byte ADS1299 serial / TCP |
| `lsl/inlet` | `acquisition.lsl.inlet` | **Universal Lab Streaming Layer (LSL)** | Network LSL inlet (`pylsl`) |
| `brainflow/board` | `acquisition.brainflow.board` | **Universal BrainFlow** | `brainflow` `BoardShim` (20+ boards) |

Documentation:
* Architecture & API Guide: [`docs/brainbox_guide.md`](docs/brainbox_guide.md)
* Protocol Specifications: [`docs/protocols/`](docs/protocols) and [`docs/reverse-engineering/`](docs/reverse-engineering)

> **Status:** Validated against built-in simulators and loopback servers; not yet certified on live clinical hardware. Firmware upgrade commands are deliberately not implemented. Automated PSG metrics are assistive tools for research and engineering review, not a clinical diagnosis.

## Install

```bash
pip install -e .             # core acquisition interface + pure-stdlib TCP/UDP drivers
pip install -e .[psg]        # + numpy & scipy for real-time DSP, PSG analysis, EDF & HTML reports
pip install -e .[serial]     # + pyserial for OpenBCI / Unicorn / BITalino / Explore / FreeEEG32 USB/BT
pip install -e .[lsl]        # + pylsl for universal Lab Streaming Layer inlet
pip install -e .[brainflow]  # + brainflow for 20+ BrainFlow-supported boards
pip install -e .[ble]        # + bleak for Interaxon Muse BLE
pip install -e .[usb]        # + pyusb for USB amplifiers on Linux/macOS
pip install -e .[test]       # + pytest
```

## Universal CLI (`brainbox`)

```bash
# List all 17 registered acquisition drivers
brainbox drivers

# Inspect capabilities and channels for any driver
brainbox info --driver compumedics/grael
brainbox info --driver openbci/cyton

# Run an electrode impedance check on any impedance-capable device
brainbox impedance --driver simulator/psg --blocks 16

# Capture, analyze, and export NPZ/JSON/EDF/CSV/HTML from any driver
brainbox capture --driver simulator/psg --duration 90 --out ./output/demo
brainbox capture --driver compumedics/grael --host 192.168.1.50 --device-id 1 --duration 300
brainbox capture --driver brainvision/rda --host 192.168.1.20 --port 51234 --duration 300
brainbox capture --driver lsl/inlet --opt stream_type=EEG --duration 300
```

*(You can also run the standalone example script directly: `python examples/psg_capture_analyze.py --driver simulator/psg --duration 90 --out ./output/demo`.)*

Outputs generated per session:
* `<out>.npz` + `<out>.json` — Compressed multi-channel signals and metadata sidecar
* `<out>.edf` — Standard 16-bit EDF file (readable in EDFbrowser, MNE-Python, etc.)
* `<out>_report.json`, `<out>_epochs.csv`, `<out>_report.html` — Structured metrics and visual HTML report with SVG hypnogram

## Python API

```python
import numpy as np
from acquisition import create_device
from psg import analyze_psg_recording, build_standard_psg_montage, export_report_html, write_edf

with create_device("simulator/psg", realtime=False) as dev:
    montage = build_standard_psg_montage(dev.capabilities)
    dev.configure(montage)
    impedances = dev.measure_impedance()

    buffers = {c.channel_id: [] for c in montage}
    dev.start_acquisition()
    for block in dev.stream_blocks(max_blocks=90 * dev.capabilities.blocks_per_second):
        for cid, arr in block.channels.items():
            buffers[cid].append(arr)
    dev.stop_acquisition()

signals = {cid: np.concatenate(chunks) for cid, chunks in buffers.items()}
write_edf("output/session.edf", signals, montage)
```

### Registering a Third-Party Vendor Driver

Implement `BaseAcquisitionDevice` and register it under any `{vendor}/{device}` key (or publish it via the `brainbox.drivers` Python entry point):

```python
from acquisition import BaseAcquisitionDevice, register_driver

register_driver("acme/eeg16", MyAcmeEEGAdapter, vendor="Acme", model="EEG-16")
```

## Tests

```bash
pytest
```
