"""Question-driven, task-scoped research orchestration."""

from .contracts import (
    ResearchPlan,
    ResearchRunReport,
    ResearchRunSpec,
    StopDecision,
)


async def run_research(*args, **kwargs):
    """Load the controller lazily so ``python -m ...controller`` has no import cycle warning."""

    from .controller import run_research as _run_research

    return await _run_research(*args, **kwargs)

__all__ = [
    "ResearchPlan",
    "ResearchRunReport",
    "ResearchRunSpec",
    "StopDecision",
    "run_research",
]
