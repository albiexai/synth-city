"""#1256: the numbers behind the Overview campaign health block (design section 8).

Read only. It reads a snapshot, never applies anything and writes nothing. A finished campaign reads its frozen version.
A live one reads the snapshot that the bottleneck route also uses (cached for a short time, so a polling panel does not
read GitHub on every call). A number that the factory has not recorded is None with a reason, never zero.

Cost: ``cost`` is an optional section of the snapshot payload, written by the cost headline (#1488). A snapshot
without that section reads as unavailable with the reason ``cost_not_recorded``.
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from app.models.database import Campaign, CampaignSnapshot
from app.services import campaign_snapshot_service as snapshots
from app.services.campaign_cost_service import HealthCost, HealthCostWithUnattributed
from app.services.retro_bottleneck_service import BottleneckWindow


class CampaignHealthResponse(BaseModel):
    schema_version: Literal[1] = 1
    campaign_id: int
    source: Literal["live", "frozen", "building", "unavailable"]
    as_of: datetime | None  # the cutoff that the numbers describe
    item_time: snapshots.ItemTimeSection | None
    item_time_reason: str | None  # why there is no item time
    cost: HealthCostWithUnattributed | HealthCost
    bottleneck: BottleneckWindow | None  # the last-four-hours window of the ranking
    bottleneck_reason: str | None
    actor_labels: dict[str, str] = {}  # #1565: the snapshot's names of its member actors, for the window's stages


def _cost(payload: dict | None, missing: str) -> HealthCost:
    section = (payload or {}).get("cost")
    if section is None:
        return HealthCost(reasons=[missing])
    try:
        if isinstance(section, dict) and section.get("unattributed") is not None:
            return HealthCostWithUnattributed.model_validate(section)
        return HealthCost.model_validate(section)
    except ValidationError:
        return HealthCost(reasons=["cost_section_invalid"])


def _section(model, payload: dict | None, key: str, missing: str):
    value = (payload or {}).get(key)
    if value is None:
        return None, missing
    try:
        return model.model_validate(value), None
    except ValidationError:
        return None, f"{key}_invalid"


def _live_health(campaign_id: int, snapshot: snapshots.Snapshot) -> CampaignHealthResponse:
    cost = snapshot.cost
    if cost is None:
        headline = HealthCost(reasons=["cost_not_recorded"])
    else:
        fields = {name: getattr(cost, name) for name in HealthCost.model_fields}
        headline = (HealthCostWithUnattributed(**fields, unattributed=cost.unattributed)
                    if cost.unattributed is not None else HealthCost(**fields))
    window = snapshot.bottlenecks.last_four_hours if snapshot.bottlenecks is not None else None
    return CampaignHealthResponse(
        campaign_id=campaign_id, source="live", as_of=snapshot.as_of, item_time=snapshot.item_time,
        item_time_reason="snapshot_without_item_time" if snapshot.item_time is None else None,
        cost=headline, bottleneck=window, bottleneck_reason="snapshot_without_bottlenecks" if window is None else None,
        actor_labels=snapshot.actor_labels)


def _stored_health(campaign_id: int, payload: dict | None,
                   source: Literal["frozen", "building", "unavailable"]) -> CampaignHealthResponse:
    missing = {"building": "snapshot_building", "unavailable": "no_snapshot"}.get(source)
    item_time, item_reason = _section(snapshots.ItemTimeSection, payload, "item_time", missing or "snapshot_without_item_time")
    bottlenecks = (payload or {}).get("bottlenecks")
    window, window_reason = _section(BottleneckWindow, bottlenecks or {}, "last_four_hours",
                                     missing or "snapshot_without_bottlenecks")
    labels = (payload or {}).get("actor_labels")
    labels = {key: value for key, value in labels.items() if isinstance(key, str) and isinstance(value, str)} \
        if isinstance(labels, dict) else {}
    as_of = datetime.fromisoformat(payload["as_of"]) if payload and payload.get("as_of") else None
    return CampaignHealthResponse(
        campaign_id=campaign_id, source=source, as_of=as_of, item_time=item_time, item_time_reason=item_reason,
        cost=_cost(payload, missing or "cost_not_recorded"), bottleneck=window, bottleneck_reason=window_reason,
        actor_labels=labels)


async def campaign_health(db, campaign: Campaign, client) -> CampaignHealthResponse:
    if campaign.status == "finished":
        stored = (await db.execute(select(CampaignSnapshot.payload)
            .where(CampaignSnapshot.campaign_id == campaign.id, CampaignSnapshot.purpose == snapshots.FINAL)
            .order_by(CampaignSnapshot.version.desc()).limit(1))).one_or_none()
        if stored is None:
            return _stored_health(campaign.id, None, "unavailable")
        return _stored_health(campaign.id, stored.payload, "frozen")
    snapshot = await snapshots.read_live_snapshot(db, campaign, client)
    if snapshot is None:
        return _stored_health(campaign.id, None, "building")
    return _live_health(campaign.id, snapshot)
