"""SkyGravity runtime package: orchestrator and MCP server."""

from __future__ import annotations

from .audio_io import (
    AudioBackend,
    MemoryAudioBackend,
    NullAudioBackend,
    SoundDeviceAudioBackend,
    SubprocessAudioBackend,
    create_audio_backend,
    detect_audio_backend,
    parse_pcm_sample_rate,
)
from .live_board import BoardHub, CDPBoardBackend, LiveBoardServer, run_overlay_demo
from .live_runner import LiveRunnerConfig, LiveSessionRunner
from .mcp_server import SkyGravityMCPServer
from .orchestrator import SkyGravityOrchestrator
from .tiled_overlay import (
    ScreenRect,
    SlotWindowBinding,
    compute_tile_rects,
    resolve_region_rect,
)

__all__ = [
    "AudioBackend",
    "BoardHub",
    "CDPBoardBackend",
    "LiveBoardServer",
    "LiveRunnerConfig",
    "LiveSessionRunner",
    "MemoryAudioBackend",
    "NullAudioBackend",
    "ScreenRect",
    "SkyGravityMCPServer",
    "SkyGravityOrchestrator",
    "SlotWindowBinding",
    "SoundDeviceAudioBackend",
    "SubprocessAudioBackend",
    "compute_tile_rects",
    "create_audio_backend",
    "detect_audio_backend",
    "parse_pcm_sample_rate",
    "resolve_region_rect",
    "run_overlay_demo",
]
