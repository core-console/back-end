"""Authoritative preview, durable confirmation and immutable correction history."""

from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from core_console.database.dependencies import get_session
from core_console.modules.finance.advance_correction_schemas import (
    AdvanceAttributionCorrectionCommandV2,
    AdvanceAttributionCorrectionDraft,
    AdvanceCancellationCommandV4,
    AdvanceCancellationDraft,
    AdvanceCorrectionDraftV1,
    AdvanceCorrectionPreview,
    AdvanceCorrectionResponse,
    AdvanceDateCorrectionCommandV3,
    AdvanceDateCorrectionDraft,
)
from core_console.modules.finance.advance_corrections import (
    inspect_advance_correction,
    list_advance_corrections,
    preview_advance_correction,
)
from core_console.modules.finance.advances import _problem, require_advance_ledger
from core_console.modules.finance.api import _run_finance_workflow
from core_console.modules.finance.submission_api import _header_parameter, _post_create
from core_console.modules.finance.submission_schemas import (
    AdvanceCorrectionCreatedReceipt,
    AdvanceCorrectionFailureResponse,
)
from core_console.modules.users.dependencies import require_active_user
from core_console.modules.users.identity import CurrentUser
from core_console.problems import ProblemDetails

router = APIRouter(prefix="/api/finance/ledgers/{ledgerId}", tags=["Finance"])
_ERRORS: dict[int | str, dict[str, Any]] = {
    s: {"model": ProblemDetails} for s in (403, 404, 409, 422, 500, 503)
}


def _request_schema(model: type[AdvanceCorrectionDraftV1]) -> dict[str, object]:
    schema = model.model_json_schema()
    definitions = schema.pop("$defs")
    schema["required"].remove("debtorAttribution")

    def inline(value: Any) -> Any:
        if isinstance(value, dict):
            if "$ref" in value:
                return inline(definitions[value["$ref"].rsplit("/", 1)[1]])
            return {key: inline(item) for key, item in value.items()}
        if isinstance(value, list):
            return [inline(item) for item in value]
        return value

    date_model = (
        AdvanceDateCorrectionCommandV3
        if issubclass(model, AdvanceAttributionCorrectionCommandV2)
        else AdvanceDateCorrectionDraft
    )
    cancel_model = (
        AdvanceCancellationCommandV4
        if issubclass(model, AdvanceAttributionCorrectionCommandV2)
        else AdvanceCancellationDraft
    )
    return {
        "anyOf": [
            cast(dict[str, object], inline(schema)),
            date_model.model_json_schema(),
            cancel_model.model_json_schema(),
        ]
    }


@router.post(
    "/advance-corrections/preview",
    operation_id="previewFinanceAdvanceCorrection",
    response_model=AdvanceCorrectionPreview,
    response_model_exclude_defaults=True,
    responses=_ERRORS,
    openapi_extra={
        "security": [],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": _request_schema(AdvanceAttributionCorrectionDraft)}
            },
        },
    },
)
async def post_preview(
    ledger_id: Annotated[UUID, Path(alias="ledgerId")],
    request: Request,
    actor: Annotated[CurrentUser, Depends(require_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdvanceCorrectionPreview:
    await _run_finance_workflow(require_advance_ledger(session, actor.id, ledger_id))
    try:
        draft: AdvanceCorrectionDraftV1 | AdvanceDateCorrectionDraft | AdvanceCancellationDraft
        draft = TypeAdapter(
            AdvanceCorrectionDraftV1
            | AdvanceAttributionCorrectionDraft
            | AdvanceDateCorrectionDraft
            | AdvanceCancellationDraft
        ).validate_json(await request.body())
    except ValidationError:
        raise _problem(
            422, "validation_error", "The request did not satisfy the API contract."
        ) from None
    return await _run_finance_workflow(
        preview_advance_correction(session, owner_id=actor.id, ledger_id=ledger_id, draft=draft)
    )


@router.post(
    "/advance-corrections",
    operation_id="createFinanceAdvanceCorrection",
    status_code=201,
    response_model=AdvanceCorrectionCreatedReceipt,
    responses={
        **_ERRORS,
        400: {"model": ProblemDetails},
        **{s: {"model": AdvanceCorrectionFailureResponse} for s in (404, 409, 422)},
    },
    openapi_extra={
        "security": [],
        "parameters": [
            _header_parameter("Idempotency-Key", format="uuid"),
            _header_parameter("Finance-Command-Version"),
            _header_parameter("Finance-Submission-Owner", format="uuid"),
        ],
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _request_schema(AdvanceAttributionCorrectionCommandV2)
                }
            },
        },
    },
)
async def post_correction(
    request: Request,
    ledger_id: Annotated[UUID, Path(alias="ledgerId")],
    actor: Annotated[CurrentUser, Depends(require_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JSONResponse:
    return await _post_create(request, actor, session, "createFinanceAdvanceCorrection", ledger_id)


@router.get(
    "/advance-corrections/{correctionId}",
    operation_id="getFinanceAdvanceCorrection",
    response_model=AdvanceCorrectionResponse,
    response_model_exclude_defaults=True,
    responses=_ERRORS,
    openapi_extra={"security": []},
)
async def get_correction(
    ledger_id: Annotated[UUID, Path(alias="ledgerId")],
    correction_id: Annotated[UUID, Path(alias="correctionId")],
    actor: Annotated[CurrentUser, Depends(require_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdvanceCorrectionResponse:
    return await _run_finance_workflow(
        inspect_advance_correction(
            session, owner_id=actor.id, ledger_id=ledger_id, correction_id=correction_id
        )
    )


@router.get(
    "/advances/{advanceId}/corrections",
    operation_id="listFinanceAdvanceCorrections",
    response_model=list[AdvanceCorrectionResponse],
    response_model_exclude_defaults=True,
    responses=_ERRORS,
    openapi_extra={"security": []},
)
async def get_history(
    ledger_id: Annotated[UUID, Path(alias="ledgerId")],
    advance_id: Annotated[UUID, Path(alias="advanceId")],
    actor: Annotated[CurrentUser, Depends(require_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[AdvanceCorrectionResponse]:
    return await _run_finance_workflow(
        list_advance_corrections(
            session, owner_id=actor.id, ledger_id=ledger_id, advance_id=advance_id
        )
    )
