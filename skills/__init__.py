"""Jarvis Skill contracts.

A Skill is a named, reusable workflow that expands into existing Tool calls.
Skills never talk to the voice Runtime directly; Tool permissions and storage
remain owned by the existing Agent layer.
"""
from dataclasses import dataclass, field
from typing import Any, Protocol


class SkillExecutionError(RuntimeError):
    """The workflow was selected, but could not be safely prepared or run."""


@dataclass(frozen=True)
class SkillStep:
    """One ordered Tool call inside a Skill workflow."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)


class Skill(Protocol):
    """A reusable workflow definition."""

    name: str
    description: str

    def build_steps(self, inputs: dict[str, Any]) -> list[SkillStep]:
        """Validate all inputs, then return the complete ordered workflow."""
        ...
