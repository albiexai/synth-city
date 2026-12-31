"""#1243: the Director's campaign actions. Director only: the operator key over the UI or the operator API."""
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, PositiveInt
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import (
    operator_write_context,
    require_mail_session,
    require_session_slot,
)
from app.database import get_db
from app.models.api_model import format_utc_time
from app.models.database import AgentTeamPreset, Campaign, MailAgentSession
from app.models.schemas import (
    CampaignDesignAcceptance,
    CampaignDesignDeliveryAcceptanceRequest,
    CampaignDesignVerdict,
    CampaignStartUpdate,
)
from app.services import campaign_design_review_service as design_reviews
from app.services import campaign_finish_service as finish
from app.services import campaign_pace_service as pace
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.github_client import github_client
from app.services.campaign_pace_catalog import Submission

router = APIRouter()
_STATUS = {"campaign_not_found": 404, "campaign_team_not_found": 404,
           "campaign_not_active": 409, "campaign_start_changed": 409, "campaign_already_active": 409,
           "campaign_selector_invalid": 422, "campaign_start_invalid": 422,
           "campaign_start_in_future": 422, "campaign_finish_deadline_invalid": 422}


@contextmanager
def _campaign_errors():
    """#1659 (DUP-09): a campaign service error is the same HTTP error on every route that raises it plainly."""
    try:
        yield
    except campaigns.CampaignError as error:
        raise HTTPException(_STATUS.get(error.code, 409), error.code) from None


class CampaignCreateRequest(BaseModel):
    selector: str
    started_at: datetime | None = None


class CampaignSelectorUpdate(BaseModel):
    selector: str
    expected_selector: str


@router.get("/{preset_id}/campaign/start")
async def preview_campaign_start(preset_id: int, db: AsyncSession = Depends(get_db)):
    team = await db.get(AgentTeamPreset, preset_id) if 0 < preset_id < 2**63 else None
    if team is None:
        raise HTTPException(404, "campaign_team_not_found")
    if await campaigns.current(db, preset_id) is not None:
        raise HTTPException(409, "campaign_already_active")
    selectors = await campaigns.start_selectors(db, team, github_client)
    first_dispatch = await campaigns.first_dispatch(db, team, github_client)
    if first_dispatch is None:
        return {"selectors": selectors}
    started_at, source = first_dispatch
    return {"selectors": selectors, "first_dispatch": {"started_at": format_utc_time(started_at), "source": source}}


@router.post("/{preset_id}/campaign", status_code=201)
async def start_campaign(preset_id: int, request: CampaignCreateRequest,
                         context: dict = Depends(operator_write_context),
                         db: AsyncSession = Depends(get_db)):
    if not 0 < preset_id < 2**63:
        raise HTTPException(404, "campaign_team_not_found")
    now = datetime.now(UTC)
    started_at = request.started_at or now
    try:
        started = audit._naive(started_at)
    except OverflowError:
        raise HTTPException(422, "campaign_start_invalid") from None
    if started > now.replace(tzinfo=None):
        raise HTTPException(422, "campaign_start_in_future")
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    with _campaign_errors():
        campaign = await campaigns.start(db, preset_id, request.selector, started_at=started_at, actor=actor)
    return {"campaign_id": campaign.id, "preset_id": campaign.preset_id, "selector": campaign.selector,
            "status": campaign.status, "started_at": campaign.started_at}


@router.patch("/{preset_id}/campaign/start")
async def adjust_campaign_start(preset_id: int, request: CampaignStartUpdate,
                                context: dict = Depends(operator_write_context),
                                db: AsyncSession = Depends(get_db)):
    """Adjust the start of the team's active campaign, for one created on upgrade or started by hand (design §2)."""
    if not 0 < preset_id < 2**63:
        raise HTTPException(404, "campaign_not_found")
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    with _campaign_errors():
        campaign = await campaigns.adjust_start(db, preset_id, started_at=request.started_at,
                                                expected_started_at=request.expected_started_at, actor=actor)
    return {"campaign_id": campaign.id, "preset_id": campaign.preset_id, "selector": campaign.selector,
            "status": campaign.status, "started_at": campaign.started_at}


@router.patch("/campaigns/{campaign_id}/selector")
async def adjust_campaign_selector(campaign_id: int, request: CampaignSelectorUpdate,
                                   context: dict = Depends(operator_write_context),
                                   db: AsyncSession = Depends(get_db)):
    if not 0 < campaign_id < 2**63:
        raise HTTPException(404, "campaign_not_found")
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    with _campaign_errors():
        campaign = await campaigns.adjust_selector(db, campaign_id, selector=request.selector,
                                                   expected_selector=request.expected_selector, actor=actor)
    return {"campaign_id": campaign.id, "selector": campaign.selector}


class CampaignFinishRequest(BaseModel):
    expected_open_issues: list[tuple[str, int]]
    expected_other_factory_issues: list[tuple[str, int]] = []  # those of the open ones that stay with another factory


class CampaignFinishTimeLimit(BaseModel):
    duration_seconds: PositiveInt


@router.get("/campaigns/{campaign_id}/finish")
async def preview_campaign_finish(campaign_id: int, db: AsyncSession = Depends(get_db)):
    with _campaign_errors():
        return await finish.preview(db, campaign_id, github_client)


@router.patch("/campaigns/{campaign_id}/finish/time-limit")
async def update_campaign_finish_time_limit(campaign_id: int, request: CampaignFinishTimeLimit,
                                           context: dict = Depends(operator_write_context),
                                           db: AsyncSession = Depends(get_db)):
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    with _campaign_errors():
        return await finish.set_time_limit(db, campaign_id, duration_seconds=request.duration_seconds, actor=actor)


@router.post("/campaigns/{campaign_id}/finish/freeze-now")
async def freeze_campaign_now(campaign_id: int, context: dict = Depends(operator_write_context),
                              db: AsyncSession = Depends(get_db)):
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    with _campaign_errors():
        return await finish.freeze(db, campaign_id, actor=actor)


@router.post("/campaigns/{campaign_id}/finish")
async def start_campaign_finish(campaign_id: int, request: CampaignFinishRequest,
                                context: dict = Depends(operator_write_context),
                                db: AsyncSession = Depends(get_db)):
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    try:
        return await finish.start(db, campaign_id, github_client, actor=actor,
                                  expected_open_issues=request.expected_open_issues,
                                  expected_other_factory_issues=request.expected_other_factory_issues)
    except campaigns.CampaignError as error:
        if error.code == "campaign_finish_design_blocked":
            raise HTTPException(409, {"code": error.code, "message":
                "Design review work still blocks this campaign. Reopen the finish preview to see what remains."}) from None
        raise HTTPException(_STATUS.get(error.code, 409), error.code) from None


@router.post("/campaigns/{campaign_id}/snapshot/recompute", status_code=204)
async def recompute_campaign_snapshot(campaign_id: int, context: dict = Depends(operator_write_context),
                                      db: AsyncSession = Depends(get_db)) -> Response:
    """Append a version of a finished campaign's snapshot."""
    if not 0 < campaign_id < 2**63:
        raise HTTPException(422, "invalid_filter")
    campaign = await db.get(Campaign, campaign_id)
    if campaign is None:
        raise HTTPException(404, "campaign_not_found")
    if campaign.status != "finished":
        raise HTTPException(409, "campaign_snapshot_not_frozen")
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    with _campaign_errors():
        await snapshots.recompute(db, campaign, github_client, actor=actor)
    return Response(status_code=204)


@router.get("/campaigns/{campaign_id}/pace-summary")
async def read_campaign_pace(campaign_id: Annotated[int, Path(gt=0, lt=2**63)],
                             db: Annotated[AsyncSession, Depends(get_db)],
                             version_id: Annotated[int | None, Query(gt=0, lt=2**63)] = None):
    try:
        return await pace.read(db, campaign_id, version_id=version_id)
    except pace.PaceError as error:
        raise HTTPException(error.status, error.detail()) from None


@router.post("/campaigns/{campaign_id}/pace-summary", status_code=201)
async def ask_campaign_pace(campaign_id: Annotated[int, Path(gt=0, lt=2**63)],
                            db: Annotated[AsyncSession, Depends(get_db)]):
    try:
        return await pace.ask_again(db, campaign_id)
    except pace.PaceError as error:
        raise HTTPException(error.status, error.detail()) from None


@router.post("/campaign-summaries/{request_id}")
async def submit_campaign_pace(request_id: Annotated[int, Path(gt=0, lt=2**63)], request: Submission,
                               session: Annotated[MailAgentSession, Depends(require_mail_session)],
                               db: Annotated[AsyncSession, Depends(get_db)]):
    require_session_slot(session)
    try:
        return await pace.submit(db, request_id, request, session=session)
    except pace.PaceError as error:
        await db.rollback()
        raise HTTPException(error.status, error.detail()) from None


@router.get("/campaign-design-reviews")
async def list_campaign_design_reviews(session: Annotated[MailAgentSession, Depends(require_mail_session)],
                                       db: Annotated[AsyncSession, Depends(get_db)]):
    require_session_slot(session)
    try:
        return await design_reviews.list_reviews(db, session)
    except design_reviews.DesignReviewError as error:
        raise HTTPException(error.status, error.code) from None


@router.post("/campaign-design-reviews/{review_id}/verdict")
async def record_campaign_design_verdict(review_id: int, request: CampaignDesignVerdict,
                                         session: Annotated[MailAgentSession, Depends(require_mail_session)],
                                         db: Annotated[AsyncSession, Depends(get_db)]):
    require_session_slot(session)
    try:
        return await design_reviews.record_verdict(db, review_id, session, request, github_client)
    except design_reviews.DesignReviewError as error:
        await db.rollback()
        raise HTTPException(error.status, error.code) from None


@router.post("/campaign-design-findings/{finding_id}/accept")
async def accept_campaign_design_finding(finding_id: int, request: CampaignDesignAcceptance,
                                         context: Annotated[dict, Depends(operator_write_context)],
                                         db: Annotated[AsyncSession, Depends(get_db)]):
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    try:
        return await design_reviews.accept_finding(db, finding_id, request.reason, actor)
    except design_reviews.DesignReviewError as error:
        await db.rollback()
        raise HTTPException(error.status, error.code) from None


@router.post("/campaigns/{campaign_id}/design-delivery/{scope_id}/{issue_number}/accept")
async def accept_campaign_design_delivery(campaign_id: int, scope_id: int, issue_number: int,
                                          request: CampaignDesignDeliveryAcceptanceRequest,
                                          context: Annotated[dict, Depends(operator_write_context)],
                                          db: Annotated[AsyncSession, Depends(get_db)]):
    actor = audit.derive_actor(actor_kind="operator", via=context["via"], session_id=context.get("session_id"))
    try:
        return await design_reviews.accept_delivery(db, campaign_id, scope_id, issue_number, request.feature_digest,
                                                    request.reason, actor, github_client)
    except design_reviews.DesignReviewError as error:
        await db.rollback()
        raise HTTPException(error.status, error.code) from None
