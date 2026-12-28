import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER = [sys.executable, str(ROOT / "examples" / "notes_server.py")]
AGENT = ROOT / "examples" / "demo_agent.py"
SCENARIOS = ROOT / "scenarios"
