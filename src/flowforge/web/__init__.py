"""Local Web UI backend and static console for FlowForge-agy (FFa)."""

from flowforge.web.manager import RunManager
from flowforge.web.server import create_app

__all__ = ["RunManager", "create_app"]
