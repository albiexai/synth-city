"""DP-C3a: which departed issues are in a campaign again. The Overview, the Work page and the snapshots share it."""
from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from app.services.campaign_progress_service import IssueKey, naive_utc


@dataclass(frozen=True)
class Membership:
    returned: frozenset[IssueKey]
    departed: frozenset[IssueKey]
    unverified: frozenset[IssueKey]  # departed, with a later work item that cannot be checked


def latest_departures(departures, cutoff: datetime) -> dict:
    """The departure that decides for each issue: the latest one up to ``cutoff``."""
    return {(departure.repo.lower(), departure.issue_number): departure
            for departure in sorted(departures, key=lambda entry: naive_utc(entry.at))
            if naive_utc(departure.at) <= naive_utc(cutoff)}


def membership(departures, admissions: Iterable[tuple[IssueKey, int, datetime]],
               selected: Mapping[str, Collection[int]], *, observed_at: datetime, cutoff: datetime,
               by_milestone: bool) -> Membership:
    """Apply one campaign reading to the issues that left.

    ``admissions`` gives each work item's issue, id and admission time. ``selected`` maps each repository that the
    reading read completely to the departed numbers it still selects; an unread repository is absent.
    ``observed_at`` is when the reading began, before its GitHub requests.
    """
    observed_at, cutoff = naive_utc(observed_at), naive_utc(cutoff)
    latest = latest_departures(departures, cutoff)
    later = {issue for issue, item_id, admitted in admissions
             if issue in latest and item_id != latest[issue].work_item_id
             and naive_utc(latest[issue].at) < naive_utc(admitted) <= cutoff}
    returned, unverified = set(), set()
    for issue, departure in latest.items():
        if departure.outcome != "deferred":  # a superseded issue never returns
            continue
        repository, number = issue
        readable = observed_at <= cutoff and repository in selected
        if issue in later and (departure.work_item_id is None or not readable):
            unverified.add(issue)
        elif readable and number in selected[repository] and (
                issue in later or by_milestone and naive_utc(departure.at) < observed_at):
            returned.add(issue)
    return Membership(frozenset(returned), frozenset(latest) - returned, frozenset(unverified))
