"""Configure sys.path so tests can import validate_skill directly."""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parents[2] / "plugins" / "claude-skills" / "skills" / "create-skill" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))
