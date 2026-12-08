"""Tests for validate_skill.py frontmatter key checks."""

from __future__ import annotations

import subprocess
import sys

import pytest
import validate_skill as validator_module
from validate_skill import validate_skill


def _write_skill(tmp_path, extra_frontmatter):
    skill_dir = tmp_path / "demo-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo-skill\n"
        "description: Use when the user asks for a demo.\n"
        f"{extra_frontmatter}"
        "---\n\n# Demo\n"
    )
    return skill_dir


@pytest.mark.parametrize(
    "line",
    [
        "context: fork\n",
        "agent: Explore\n",
        "effort: xhigh\n",
        "model: sonnet\n",
        "paths: \"*.py\"\n",
        "shell: bash\n",
        "when_to_use: Use after a deploy.\n",
        "disallowed-tools: Write\n",
        "background: true\n",
    ],
)
def test_documented_keys_pass(tmp_path, line):
    ok, message = validate_skill(_write_skill(tmp_path, line))
    assert ok, message


def test_unknown_key_still_rejected(tmp_path):
    ok, message = validate_skill(_write_skill(tmp_path, "colour: blue\n"))
    assert not ok
    assert "colour" in message


def test_usage_error_exits_2():
    result = subprocess.run(
        [sys.executable, validator_module.__file__],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "Usage" in result.stdout
