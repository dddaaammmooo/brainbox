"""Registration of all built-in ``acquisition/{vendor}/{device}`` drivers."""

from __future__ import annotations

from .biosemi.activetwo import BioSemiActiveTwoAdapter
from .brainflow.board import BrainFlowAdapter
from .brainvision.rda import BrainVisionRDAAdapter
from .compumedics.eseries import ESeriesAdapter
from .compumedics.grael import GraelAdapter
from .compumedics.neuvo import NeuvoAdapter
from .compumedics.nuamps import NuAmpsAdapter
from .compumedics.siesta import SiestaAdapter
from .compumedics.synamps import SynAmpsAdapter
from .freeeeg.freeeeg32 import FreeEEG32Adapter
from .gtec.unicorn import UnicornAdapter
from .interaxon.muse import MuseAdapter
from .lsl.inlet import LSLInletAdapter
from .mentalab.explore import MentalabExploreAdapter
from .openbci.cyton import OpenBCICytonAdapter
from .plux.bitalino import BITalinoAdapter
from .registry import DeviceRegistry
from .simulator.psg import SimulatedPSGAdapter


def register_builtin_drivers(registry: DeviceRegistry) -> None:
    """Register every built-in ``{vendor}/{device}`` adapter into ``registry``."""
    registry.register(
        "simulator/psg",
        SimulatedPSGAdapter,
        vendor="Simulator",
        model="PSG-Synthetic",
        description="Hardware-free synthetic PSG generator for testing and demos",
    )
    registry.register(
        "compumedics/grael",
        GraelAdapter,
        vendor="Compumedics",
        model="Grael",
        description="Compumedics Grael PSG / EEG over Ethernet (UDP 5705 + TCP 5707)",
    )
    registry.register(
        "compumedics/siesta",
        SiestaAdapter,
        vendor="Compumedics",
        model="Siesta",
        description="Compumedics Siesta wireless PSG / EEG",
    )
    registry.register(
        "compumedics/eseries",
        ESeriesAdapter,
        vendor="Compumedics",
        model="E-Series",
        description="Compumedics E-Series multicast PSG / EEG",
    )
    registry.register(
        "compumedics/neuvo",
        NeuvoAdapter,
        vendor="Compumedics",
        model="Neuvo",
        description="Compumedics Neuvo high-density EEG over TCP (port 4567)",
    )
    registry.register(
        "compumedics/nuamps",
        NuAmpsAdapter,
        vendor="Compumedics",
        model="NuAmps",
        description="Compumedics NuAmps / ScanLT 40-ch USB EEG",
    )
    registry.register(
        "compumedics/synamps",
        SynAmpsAdapter,
        vendor="Compumedics",
        model="SynAmps",
        description="Compumedics SynAmps2 / SynAmps RT 70-slot USB EEG",
    )
    registry.register(
        "brainvision/rda",
        BrainVisionRDAAdapter,
        vendor="Brain Products",
        model="BrainVision-RDA",
        description="Brain Products amplifiers via BrainVision RDA TCP (port 51234)",
    )
    registry.register(
        "biosemi/activetwo",
        BioSemiActiveTwoAdapter,
        vendor="BioSemi",
        model="ActiveTwo",
        description="BioSemi ActiveTwo via ActiView TCP stream (port 778)",
    )
    registry.register(
        "openbci/cyton",
        OpenBCICytonAdapter,
        vendor="OpenBCI",
        model="Cyton",
        description="OpenBCI Cyton (8 ch) / Cyton+Daisy (16 ch) binary serial or TCP protocol",
    )
    registry.register(
        "gtec/unicorn",
        UnicornAdapter,
        vendor="g.tec",
        model="Unicorn-Hybrid-Black",
        description="g.tec Unicorn Hybrid Black 45-byte serial-over-Bluetooth / TCP protocol",
    )
    registry.register(
        "plux/bitalino",
        BITalinoAdapter,
        vendor="PLUX",
        model="BITalino",
        description="PLUX BITalino 6-ch analog CRC4 Bluetooth serial / TCP protocol",
    )
    registry.register(
        "mentalab/explore",
        MentalabExploreAdapter,
        vendor="Mentalab",
        model="Explore",
        description="Mentalab Explore 4/8/32-ch ExG binary packet protocol",
    )
    registry.register(
        "interaxon/muse",
        MuseAdapter,
        vendor="Interaxon",
        model="Muse-2/S",
        description="Interaxon Muse 2 / Muse S 12-bit packed BLE EEG protocol",
    )
    registry.register(
        "freeeeg/freeeeg32",
        FreeEEG32Adapter,
        vendor="FreeEEG",
        model="FreeEEG32",
        description="FreeEEG32 open-source 32-channel ADS1299 serial / TCP protocol",
    )
    registry.register(
        "lsl/inlet",
        LSLInletAdapter,
        vendor="LSL",
        model="StreamInlet",
        description="Universal Lab Streaming Layer (LSL) inlet for any LSL-capable amplifier",
    )
    registry.register(
        "brainflow/board",
        BrainFlowAdapter,
        vendor="BrainFlow",
        model="BoardShim",
        description="Universal BrainFlow adapter supporting 20+ biosensing boards",
    )
