"""TRT Site Intelligence API and persistence boundary.

The package is intentionally isolated from ``backend.main``.  Mission Control
passes its existing project/auth authorities into :func:`create_router`; the
subsystem never creates a second user or project authority.
"""

from .repository import (
    MemorySiteIntelligenceRepository,
    SiteIntelligenceRepository,
    UnavailableSiteIntelligenceRepository,
)
from .factory import build_site_intelligence_runtime
from .router import create_router
from .runtime import SiteIntelligenceRuntime
from .schemas import Actor

__all__ = [
    "Actor",
    "MemorySiteIntelligenceRepository",
    "SiteIntelligenceRepository",
    "SiteIntelligenceRuntime",
    "UnavailableSiteIntelligenceRepository",
    "build_site_intelligence_runtime",
    "create_router",
]
