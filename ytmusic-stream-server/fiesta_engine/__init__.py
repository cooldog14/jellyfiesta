"""JellyFiesta v2 acquisition engine: local Jellyfin resolution, authorized
audio providers, permanent inbox storage, and range-safe file streaming."""

from .catalog import DeezerCatalog
from .engine import AcquisitionEngine, AcquisitionError, AcquisitionUnavailable, LocalTrackExists
from .models import Track
from .streaming import file_response, progressive_response

__all__ = [
    "AcquisitionEngine",
    "AcquisitionError",
    "AcquisitionUnavailable",
    "DeezerCatalog",
    "LocalTrackExists",
    "Track",
    "file_response",
    "progressive_response",
]
