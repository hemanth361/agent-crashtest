"""agent-crashtest: break, record, replay and score the tool traffic of AI agents (MCP)."""

__version__ = "0.1.0"

from .analysis import Report, analyze  # noqa: E402
from .engine import ChaosEngine  # noqa: E402
from .scenario import Rule, Scenario  # noqa: E402

__all__ = ["ChaosEngine", "Report", "Rule", "Scenario", "__version__", "analyze"]
