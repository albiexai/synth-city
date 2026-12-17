"""Test helper: freeze a campaign's first snapshot (#1666).

Moved out of ``app/services/campaign_snapshot_service.py``: production freezes through
``campaign_finish_service``, and only these tests called this function.
"""
from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from app.models.database import Campaign, CampaignSnapshot
from app.services import campaign_snapshot_service as snapshots
from app.services.campaign_snapshot_service import Snapshot


async def freeze_snapshot(db, campaign: Campaign, client, *, actor: dict, as_of: datetime | None = None) -> Snapshot:
    """The campaign's first frozen snapshot, as the finish flow stores it.

    Idempotent (V1 review 6079984028): a repeated finish, or one racing it, returns the stored first version
    unchanged. Only the Director's recompute adds versions.
    """
    campaign_id = campaign.id
    stored = await snapshots._first(db, campaign_id)
    if stored is not None:
        return Snapshot.model_validate(stored.payload)
    end = as_of or campaign.finished_at or datetime.now(UTC).replace(tzinfo=None)
    snapshot = await snapshots.build_snapshot(db, campaign, client, as_of=end, cached=False, include_suite_growth=True)
    db.add(CampaignSnapshot(campaign_id=campaign_id, version=1, calculation_version=snapshots.CALCULATION_VERSION,
                            payload=snapshot.model_dump(mode="json"), created_by=actor["actor_kind"]))
    try:
        await db.commit()
    except IntegrityError:  # a concurrent finish stored version 1 first: return it
        await db.rollback()
        return Snapshot.model_validate((await snapshots._first(db, campaign_id)).payload)
    return snapshot
