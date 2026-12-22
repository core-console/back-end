"""Stable Finance Problem Details construction."""

from http import HTTPStatus

from core_console.problems import ApplicationProblem


def problem(status: int, code: str, detail: str) -> ApplicationProblem:
    """Build one stable Finance Problem Details failure."""
    return ApplicationProblem(
        status=status,
        title="Unprocessable Entity" if status == 422 else HTTPStatus(status).phrase,
        code=code,
        detail=detail,
    )
