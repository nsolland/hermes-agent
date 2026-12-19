"""Tool-error classification re-exported from the verification module."""
from .verification import (
    BranchEvaluation,
    CommandResult,
    classify_failure,
    evaluate_branch,
    is_retryable,
    run_command,
)

__all__ = [
    "BranchEvaluation",
    "CommandResult",
    "classify_failure",
    "evaluate_branch",
    "is_retryable",
    "run_command",
]