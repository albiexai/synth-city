"""Scope cause selection and correction evidence for authenticated review verdicts."""
from __future__ import annotations

from sqlalchemy import or_, select

from app.models.database import GithubHeadReview, GithubRequiredCheckWatch, GithubRevisionReview
from app.models.schemas import DEFAULT_REVIEW_CAUSES, GithubBlockingReview, GithubReviewCorrection


def effective_review_causes(scope) -> list[str]:
    return list(scope.review_causes or DEFAULT_REVIEW_CAUSES)


def validate_review_cause_request(verdict, cause, corrections) -> None:
    from app.services.github_approval_service import GithubApprovalError

    if cause is not None and verdict != "changes_required":
        raise GithubApprovalError("review_cause_requires_changes_required", status_code=400)
    if corrections and verdict != "accepted":
        raise GithubApprovalError("review_correction_requires_acceptance", status_code=400)


async def snapshot_review_causes(db, scope, verdict, cause) -> list[str] | None:
    from app.services.github_approval_service import GithubApprovalError

    if verdict != "changes_required":
        return None
    # Called under the review writer, after the exact-head and authority checks.
    await db.refresh(scope, attribute_names=["review_causes"], with_for_update=True)
    options = effective_review_causes(scope)
    if cause is not None and cause not in options:
        raise GithubApprovalError("review_cause_not_in_scope", status_code=400)
    return options


def _blocking_reviews(item, kind):
    head = kind == "head"
    model = GithubHeadReview if head else GithubRevisionReview
    found = select(model).where(
        model.work_item_id == item.id, model.dispatch_nonce == item.dispatch_nonce,
        model.verdict == "changes_required", model.status != "withdrawn",
    ).execution_options(populate_existing=True)
    if head:
        return model, found.where(GithubHeadReview.pr_number == item.pr_number)
    return model, found.join(GithubRequiredCheckWatch, GithubRequiredCheckWatch.id == model.watch_id).where(
        GithubRequiredCheckWatch.pr_number == item.pr_number,
        GithubRequiredCheckWatch.work_item_id == item.id,
        GithubRequiredCheckWatch.dispatch_nonce == item.dispatch_nonce,
    )


async def blocking_reviews(db, item) -> list[GithubBlockingReview]:
    """Recent findings that still need a corrected head or regression test."""
    available = []
    for kind in ("head", "revision"):
        model, query = _blocking_reviews(item, kind)
        rows = (await db.scalars(query.where(or_(model.corrected_head_sha.is_(None), model.regression_test.is_(None)))
                                 .order_by(model.created_at.desc(), model.id.desc()).limit(16))).all()
        available.extend((row, kind) for row in rows)
    return [
        GithubBlockingReview(review_id=row.id, review_kind=kind, head_sha=row.head_sha,
                             cause=row.cause, cause_options=row.cause_options,
                             corrected_head_sha=row.corrected_head_sha, regression_test=row.regression_test)
        for row, kind in sorted(available, key=lambda pair: (pair[0].created_at, pair[0].id), reverse=True)[:16]
    ]


async def attach_review_corrections(
    db, item, head_sha: str, corrections: list[GithubReviewCorrection] | None,
) -> None:
    """Link explicitly identified findings to a verified accepted head in the current transaction."""
    from app.services.github_approval_service import GithubApprovalError

    matches = []
    seen = set()
    for correction in corrections or ():
        key = correction.review_kind, correction.review_id
        if key in seen:
            raise GithubApprovalError("duplicate_review_correction", status_code=400)
        seen.add(key)
        model, query = _blocking_reviews(item, correction.review_kind)
        row = await db.scalar(query.where(model.id == correction.review_id))
        if row is None or row.head_sha == head_sha:
            raise GithubApprovalError("review_correction_not_in_attempt")
        if (row.corrected_head_sha not in (None, head_sha) or
                correction.regression_test is not None and row.regression_test not in (None, correction.regression_test)):
            raise GithubApprovalError("review_correction_conflict")
        matches.append((row, correction.regression_test))
    for row, regression_test in matches:
        row.corrected_head_sha = head_sha
        if regression_test is not None:
            row.regression_test = regression_test
