"""Campaign design verdicts through their repository and Mail interfaces."""
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from app.api.v1 import campaigns as routes
from app.config import settings
from app.database import get_db
from app.main import app
from app.models.database import (
    AgentTeamSlot,
    CampaignDesignFinding,
    GithubWorkItem,
    MailAgentSession,
    MailTeamMember,
    TeamGithubScope,
)
from app.services import campaign_design_review_service as design
from app.services import campaign_finish_service as finish
from app.services import campaign_record_service as campaigns
from app.services import campaign_snapshot_service as snapshots
from app.services import factory_audit_service as audit
from app.services.agent_mail_service import agent_mail_service
from app.services.github_app_auth_service import GithubAppUnconfigured
from app.services.github_client import GithubClient, GithubClientResponseError
from tests.agent_teams.test_campaign_asks import _member
from tests.agent_teams.test_campaign_asks import team as team  # noqa: PLC0414 (pytest fixture)
from tests.agent_teams.test_campaign_record import FakeGithub, _issue
from tests.agent_teams.test_campaign_record import db as db  # noqa: PLC0414 (pytest fixture)
from tests.agent_teams.test_campaign_record import world as world  # noqa: PLC0414 (pytest fixture)

pytestmark = pytest.mark.asyncio
_PATH = "/api/v1/agent-teams/campaign-design-reviews"
_HEAD = "a" * 40
_OPERATOR = {"X-Synth-City-Operator-Token": "design-review-operator"}
_REFERENCE = {"kind": "text", "value": "List items in priority order.",
              "source_issue_number": 10, "source_issue_url": "https://github.com/o/a1/issues/10"}


class DesignGithub(FakeGithub):
    def __init__(self):
        super().__init__(labelled={"a1": [_issue("a1", 1, "closed"), _issue("a1", 2, "closed")],
                                   "a2": [_issue("a2", 3, "closed")]})
        self.head = _HEAD
        self.created = []
        self.timeout_after_create = False
        self.recent_reads = []
        self.recent_unavailable = False

    async def get_ref(self, owner, repo, ref, *, token):
        assert (owner, repo, ref) == ("o", "a1", "release/design")
        return {"ref": f"refs/heads/{ref}", "object": {"type": "commit", "sha": self.head}}

    async def list_issues_updated_since(self, owner, repo, since, *, token=None):
        self.recent_reads.append((owner, repo, since))
        if self.recent_unavailable:
            raise GithubClientResponseError("repository issues unavailable")
        issues = list(self.labelled.get(repo, []))
        for (name, _milestone), members in self.milestone_issues.items():
            if name == repo:
                issues.extend(members)
        return list({issue["number"]: issue for issue in issues}.values())

    async def create_issue(self, owner, repo, *, title, body, labels, milestone, token):
        assert (owner, repo) == ("o", "a1")
        item = _issue(repo, 30 + len(self.created), labels=labels, milestone=milestone)
        item.update(title=title, body=body)
        self.created.append(item)
        if milestone is None:
            self.labelled[repo].append(item)
        else:
            self.milestone_issues[(repo, milestone)].append(item)
        if self.timeout_after_create:
            raise httpx.ReadTimeout("fixture response was lost")
        return item


async def _mail_session(db, member):
    member.participant_kind = "team_slot"
    token = f"fixture-review-session-{member.id}"
    row = MailAgentSession(
        member_id=member.id, team_preset_id=member.team_preset_id, team_slot_id=member.team_slot_id,
        source="mcp", session_key=token, capability_token_hash=agent_mail_service.hash_capability_token(token),
        bound_pane_pid=1234, bound_pane_proc_start="fixture-pane",
    )
    db.add(row)
    await db.flush()
    return row, {"X-Synth-City-Session-Token": token}


@pytest_asyncio.fixture
async def review_case(db, team, monkeypatch):
    first, second = [await db.get(GithubWorkItem, team.world.items[("a1", n)]) for n in (1, 2)]
    ordinary = await db.get(GithubWorkItem, team.world.items[("a2", 3)])
    scope = await db.get(TeamGithubScope, team.world.scopes["a1"])
    scope.base_ref = "origin/release/design"
    scope.design_review = {"preview_command": "project preview", "seed_command": "project seed", "viewports": [900, 420]}
    for item in (first, second):
        item.design_reference = _REFERENCE.copy()
        item.design_reference_observed = True
        item.dispatch_status = "merged"
        item.pr_number = 10 + item.issue_number
        item.last_verified_sha = str(item.issue_number) * 40
        item.owner_slot_id = team.builder.team_slot_id
    ordinary.design_reference_observed = True
    ordinary.dispatch_status = "merged"
    for scope_id in team.world.scopes.values():
        await audit.context_key_for(db, "scope", scope_id)
    reviewer, verifier_headers = await _mail_session(db, team.v1)
    _, builder_headers = await _mail_session(db, team.builder)
    _, leader_headers = await _mail_session(db, team.leader)
    _, outsider = await _member(db, team.world.other, "outside", "verifier", 0)
    _, outsider_headers = await _mail_session(db, outsider)
    await db.commit()
    fake = DesignGithub()
    monkeypatch.setattr("app.api.v1.deps.peer_process.pane_is_alive", lambda pid, start: (pid, start) == (1234, "fixture-pane"))
    monkeypatch.setattr(routes, "github_client", fake)
    monkeypatch.setattr(settings, "operator_token", _OPERATOR["X-Synth-City-Operator-Token"])

    async def use_db():
        yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, use_db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(
            db=db, scope=scope, campaign=team.campaign, campaign_id=team.campaign.id,
            items=(first, second), ordinary=ordinary, fake=fake,
            client=client, reviewer=reviewer, verifier=verifier_headers, builder=builder_headers,
            outsider=outsider_headers, leader=leader_headers, leader_slot=team.leader_slot,
        )


async def _opened(case):
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    queue = await case.client.get(_PATH, headers=case.verifier)
    assert queue.status_code == 200, queue.text
    review, = queue.json()
    return review


def _visual_verdict(**changes):
    return {
        "head_sha": _HEAD, "verdict": "matches", "run_notes": "Started the seeded integration build.",
        "evidence": [{"kind": "screenshot", "viewport": width, "url": f"https://evidence.example/view-{width}.png"}
                     for width in (900, 420)],
    } | changes


async def test_one_feature_review_opens_after_known_members_merge(review_case):
    case = review_case
    first, second = case.items
    await design.reconcile_scope(case.db, case.ordinary.scope_id, case.fake)
    assert getattr(case.fake, "read", []) == []
    assert await design.review_evidence(case.db, case.campaign_id) == []

    second.dispatch_status = "dispatched"
    await case.db.commit()
    features = await design.observe_features(case.db, case.scope.id, case.fake)
    assert features[10].ready is False
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    assert await design.review_evidence(case.db, case.campaign_id) == []

    second.dispatch_status = "merged"
    second.design_reference_observed = False
    await case.db.commit()
    assert await design.observe_features(case.db, case.scope.id, case.fake) is None
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    assert await design.review_evidence(case.db, case.campaign_id) == []
    second.design_reference_observed = True
    await case.db.commit()
    case.fake.broken.add("a1")
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    assert await design.review_evidence(case.db, case.campaign_id) == []

    case.fake.broken.clear()
    review = await _opened(case)
    assert await _opened(case) == review
    assert review["source_issue_number"] == 10 and review["verdict"] is None
    assert [row["work_item_id"] for row in review["deliveries"]] == [first.id, second.id]
    assert review["preview"] == {
        "preview_command": "project preview", "seed_command": "project seed", "viewports": [900, 420],
    }


@pytest.mark.invariant
@pytest.mark.parametrize(
    ("case_name", "status", "code"),
    [
        ("builder", 403, "design_reviewer_required"),
        ("outsider", 403, "design_reviewer_required"),
        ("verifier_owner", 403, "design_reviewer_required"),
        ("leader_verifier", 403, "design_reviewer_required"),
        ("non_verifier", 403, "design_reviewer_required"),
        ("replaced_member", 403, "design_reviewer_required"),
        ("stale_build", 409, "design_integration_head_changed"),
        ("missing_viewport", 422, "design_evidence_viewports_mismatch"),
        ("reopened_item", 409, "design_review_context_changed"),
        ("changed_delivery", 409, "design_review_context_changed"),
        ("changed_session", 403, "design_reviewer_required"),
    ],
)
async def test_design_verdict_refuses_stale_or_unauthorized_evidence(review_case, monkeypatch, case_name, status, code):
    case = review_case
    if case_name == "verifier_owner":
        # Capture the verifier's own delivery in the review before submitting the verdict.
        case.items[0].owner_slot_id = case.reviewer.team_slot_id
        await case.db.commit()
        await design.reconcile_scope(case.db, case.scope.id, case.fake)
        review, = await design.review_evidence(case.db, case.campaign_id)
    else:
        review = await _opened(case)
    payload = _visual_verdict()
    headers = case.verifier
    if case_name in {"builder", "outsider"}:
        headers = getattr(case, case_name)
    elif case_name == "leader_verifier":
        case.leader_slot.role = "verifier"
        await case.db.commit()
        headers = case.leader
    elif case_name == "non_verifier":
        slot = await case.db.get(AgentTeamSlot, case.reviewer.team_slot_id)
        slot.role = "builder"
        await case.db.commit()
    elif case_name == "replaced_member":
        # Keep the original capability and pane live while replacing its member.
        case.db.add(MailTeamMember(
            identity_key="fixture-replacement", repo_id="design", repo_path="/fixture/design", repo_name="design",
            display_name="Replacement", participant_kind="team_slot", team_preset_id=case.reviewer.team_preset_id,
            team_slot_id=case.reviewer.team_slot_id,
        ))
        await case.db.commit()
    elif case_name == "stale_build":
        case.fake.head = "b" * 40
    elif case_name == "missing_viewport":
        payload["evidence"].pop()
    elif case_name == "reopened_item":
        case.items[1].dispatch_status = "dispatched"
        await case.db.commit()
    elif case_name == "changed_delivery":
        case.items[1].last_verified_sha = "c" * 40
        await case.db.commit()
        features = await design.observe_features(case.db, case.scope.id, case.fake)
        assert features[10].ready and features[10].digest != review["feature_digest"]
    elif case_name == "changed_session":
        head = case.fake.get_ref

        async def change_session(*args, **kwargs):
            result = await head(*args, **kwargs)
            case.reviewer.closed_at = design._now()
            await case.db.commit()
            return result

        monkeypatch.setattr(case.fake, "get_ref", change_session)

    response = await case.client.post(f"{_PATH}/{review['id']}/verdict", json=payload, headers=headers)
    assert response.status_code == status and response.json()["detail"] == code
    stored, = await design.review_evidence(case.db, case.campaign_id)
    assert stored["verdict"] is None and stored["findings"] == []


async def test_cli_verdict_records_output_on_the_exact_integration_build(review_case):
    case = review_case
    case.scope.design_review = {"preview_command": "tool list --json", "viewports": []}
    await case.db.commit()
    review = await _opened(case)
    assert review["preview"]["viewports"] == []
    payload = {
        "head_sha": _HEAD, "verdict": "matches", "run_notes": "Ran the project command with realistic data.",
        "evidence": [{"kind": "output", "url": "https://evidence.example/transcript"}],
    }
    path = f"{_PATH}/{review['id']}/verdict"
    response = await case.client.post(path, headers=case.verifier, json=payload)
    assert response.status_code == 200, response.text
    recorded = response.json()
    assert recorded["verdict"] == "matches" and recorded["reviewed_head_sha"] == _HEAD
    assert recorded["reviewer_member_id"] == case.reviewer.member_id and recorded["run_notes"] == payload["run_notes"]
    case.fake.head = "b" * 40
    replayed = await case.client.post(path, headers=case.verifier, json=payload)
    assert replayed.status_code == 200 and replayed.json() == recorded
    changed = await case.client.post(path, headers=case.verifier, json=payload | {"run_notes": "A different run."})
    assert changed.status_code == 409 and changed.json()["detail"] == "design_verdict_already_recorded"
    assert (await design.review_evidence(case.db, case.campaign_id))[0]["findings"] == []


@pytest.mark.invariant
@pytest.mark.parametrize("destination", ["label", "milestone"])
async def test_findings_publish_in_campaign_once_and_only_director_accepts(review_case, destination, monkeypatch):
    case = review_case
    if destination == "milestone":
        case.campaign.selector = "milestone:Design release"
        case.fake.milestones = {"a1": [{"title": "Design release", "number": 7}]}
        case.fake.milestone_issues = {("a1", 7): [_issue("a1", n, "closed", milestone=7) for n in (1, 2)]}
        await case.db.commit()
    review = await _opened(case)
    payload = _visual_verdict(verdict="missing", findings=[
        {"element": "Empty state", "kind": "missing", "severity": "major", "detail": "No empty state appears."},
        {"element": "Menu label", "kind": "differs", "severity": "minor", "detail": "The label says Browse."},
    ])
    result = await case.client.post(f"{_PATH}/{review['id']}/verdict", json=payload, headers=case.verifier)
    assert result.status_code == 200, result.text
    evidence, = await design.review_evidence(case.db, case.campaign_id)
    pending, allowed = evidence["findings"]
    accept = f"/api/v1/agent-teams/campaign-design-findings/{allowed['id']}/accept"
    unauthenticated = await case.client.post(accept, headers=case.verifier, json={"reason": "Allow it."})
    assert unauthenticated.status_code in {401, 403}
    through_mail = await case.client.post(accept, headers=_OPERATOR | case.verifier, json={"reason": "Allow it."})
    assert through_mail.status_code == 403 and through_mail.json()["detail"]["code"] == "director_action_not_via_mail"

    await case.db.refresh(case.reviewer)
    for actor in (
        audit.derive_actor(actor_kind="member", member_id=case.reviewer.member_id, session_id=case.reviewer.id),
        audit.derive_actor(actor_kind="operator", session_id=case.reviewer.id, via="mail_tool"),
    ):
        with pytest.raises(design.DesignReviewError) as refused:
            await design.accept_finding(case.db, allowed["id"], "Allow it.", actor)
        assert refused.value.code == "design_acceptance_director_required"
    accepted = await case.client.post(accept, headers=_OPERATOR, json={"reason": "The shorter label is intentional."})
    assert accepted.status_code == 200 and accepted.json()["accepted_at"]

    case.fake.timeout_after_create = True
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    uncertain, _ = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    assert uncertain["id"] == pending["id"] and uncertain["publication"] == "uncertain"
    created, = case.fake.created
    visible = case.fake.labelled["a1"] if destination == "label" else case.fake.milestone_issues[("a1", 7)]
    visible.remove(created)
    case.scope.github_auth_mode = "app"
    case.scope.github_app_installation_id = 17
    await case.db.commit()

    async def no_write_token(*_args, purpose, **_kwargs):
        assert purpose == "campaign_issue_recovery"
        return "fixture-recovery-read"

    monkeypatch.setattr(design.github_app_auth_service, "mint_repository_token", no_write_token)
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    assert case.fake.created == [created]
    visible.append(created)
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    assert case.fake.created == [created]
    assert "Design review follow-up for #10." in created["body"]
    if destination == "label":
        assert created["labels"] == [{"name": "v4.4"}]
    else:
        assert created["milestone"] == {"number": 7}
    linked, allowed = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    assert linked["publication"] == "linked" and linked["followup_issue_url"] == created["html_url"]
    assert allowed["accepted_at"] and allowed["followup_issue_url"] is None


@pytest.mark.parametrize("legacy", [False, True])
async def test_lost_followup_response_recovers_from_the_original_selector_after_a_correction(review_case, legacy):
    case = review_case
    for issue in case.fake.labelled["a1"]:
        issue["labels"].append({"name": "corrected"})
    review = await _opened(case)
    verdict = _visual_verdict(verdict="missing", findings=[
        {"element": "Empty state", "kind": "missing", "severity": "major", "detail": "No empty state appears."},
    ])
    response = await case.client.post(f"{_PATH}/{review['id']}/verdict", json=verdict, headers=case.verifier)
    assert response.status_code == 200
    case.fake.timeout_after_create = True
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    created, = case.fake.created
    (finding,) = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    stored = await case.db.get(CampaignDesignFinding, finding["id"], populate_existing=True)
    original = case.campaign.selector
    assert (stored.publication, stored.publication_destination) == ("uncertain", {"label": "v4.4"})
    if legacy:
        stored.publication_destination = None
        await case.db.commit()

    await campaigns.adjust_selector(case.db, case.campaign_id, selector="label:corrected",
                                    expected_selector=original, actor=audit.derive_actor(actor_kind="operator"))
    await case.db.refresh(stored)
    assert stored.publication_destination == (None if legacy else {"label": "v4.4"})
    assert created not in await case.fake.list_label_issues("o", "a1", "corrected")
    await design.reconcile_scope(case.db, case.scope.id, case.fake)

    (linked,) = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    assert (linked["publication"], linked["followup_issue_url"]) == ("linked", created["html_url"])
    assert case.fake.created == [created]
    assert len(case.fake.recent_reads) == int(legacy)


@pytest.mark.parametrize("read_available", [True, False])
async def test_app_only_followup_recovery_uses_an_installation_read_token_and_leaves_other_work_eligible(
    review_case, monkeypatch, read_available,
):
    case = review_case
    review = await _opened(case)
    verdict = _visual_verdict(verdict="missing", findings=[
        {"element": "Empty state", "kind": "missing", "severity": "major", "detail": "No empty state appears."},
    ])
    response = await case.client.post(f"{_PATH}/{review['id']}/verdict", json=verdict, headers=case.verifier)
    assert response.status_code == 200
    case.fake.timeout_after_create = True
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    original, = case.fake.created
    (first,) = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    stored = await case.db.get(CampaignDesignFinding, first["id"], populate_existing=True)
    stored.publication_destination = None  # The legacy finding has only its publication marker.
    case.scope.github_auth_mode = "app"
    case.scope.github_app_installation_id = 17
    case.db.add(CampaignDesignFinding(review_id=review["id"], position=1, element="Menu label", kind="differs",
                                     severity="minor", detail="The label says Browse.", marker="<!-- pending App fixture -->"))
    await case.db.commit()
    purposes, read_headers = [], []

    async def mint(installation, owner, repo, *, purpose, cache_subject):
        assert (installation, owner, repo, cache_subject) == (17, "o", "a1", "campaign_design_followup")
        purposes.append(purpose)
        if purpose == "campaign_issue_recovery":
            if not read_available:
                raise GithubAppUnconfigured()
            return "fixture-installation-read"
        assert purpose == "issue_difficulty"
        return "fixture-pending-write"

    def handle_read(request):
        assert (request.method, request.url.path) == ("GET", "/repos/o/a1/issues")
        read_headers.append(request.headers.get("authorization"))
        return httpx.Response(200, json=[original])

    monkeypatch.setattr(design.github_app_auth_service, "mint_repository_token", mint)
    case.fake.timeout_after_create = False
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle_read), base_url="https://api.github.com") as http:
        app_only = GithubClient(http=http, token="")
        monkeypatch.setattr(case.fake, "list_issues_updated_since", app_only.list_issues_updated_since)
        await design.reconcile_scope(case.db, case.scope.id, case.fake)

    recovered, pending = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    assert purposes == ["campaign_issue_recovery", "issue_difficulty"]
    assert read_headers == (["Bearer fixture-installation-read"] if read_available else [])
    assert recovered["followup_issue_url"] == (original["html_url"] if read_available else None)
    assert recovered["publication"] == ("linked" if read_available else "uncertain")
    first_issue, second_issue = case.fake.created
    assert first_issue == original
    assert (pending["publication"], pending["followup_issue_url"]) == ("linked", second_issue["html_url"])


@pytest.mark.parametrize("historical_unavailable", [False, True])
async def test_milestone_followups_recover_by_number_and_unavailable_history_does_not_stop_pending_work(
    review_case, monkeypatch, historical_unavailable,
):
    case = review_case
    original = "milestone:Design release"
    case.campaign.selector = original
    case.fake.milestones = {"a1": [{"title": "Design release", "number": 7}]}
    case.fake.milestone_issues = {("a1", 7): [_issue("a1", n, "closed", milestone=7) for n in (1, 2)]}
    await case.db.commit()
    review = await _opened(case)
    verdict = _visual_verdict(verdict="missing", findings=[
        {"element": "Empty state", "kind": "missing", "severity": "major", "detail": "No empty state appears."},
    ])
    response = await case.client.post(f"{_PATH}/{review['id']}/verdict", json=verdict, headers=case.verifier)
    assert response.status_code == 200
    case.fake.timeout_after_create = True
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    created, = case.fake.created
    (first,) = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    stored = await case.db.get(CampaignDesignFinding, first["id"], populate_existing=True)
    assert (stored.publication, stored.publication_destination) == ("uncertain", {"milestone": 7})

    case.fake.milestones["a1"][0]["title"] = "Renamed release"
    corrected = "milestone:Renamed release"
    if historical_unavailable:
        corrected = "label:v4.4"
        case.fake.recent_unavailable = True

        async def unavailable(*_args):
            raise GithubClientResponseError("historical milestone issues unavailable")

        monkeypatch.setattr(case.fake, "list_milestone_issues", unavailable)
    await campaigns.adjust_selector(case.db, case.campaign_id, selector=corrected,
                                    expected_selector=original, actor=audit.derive_actor(actor_kind="operator"))
    case.db.add(CampaignDesignFinding(review_id=review["id"], position=1, element="Menu label", kind="differs",
                                     severity="minor", detail="The label says Browse.", marker="<!-- pending fixture -->"))
    await case.db.commit()

    case.fake.timeout_after_create = False
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    recovered, second = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    assert recovered["publication"] == ("uncertain" if historical_unavailable else "linked")
    assert recovered["followup_issue_url"] == (None if historical_unavailable else created["html_url"])
    first_issue, second_issue = case.fake.created
    assert first_issue == created
    assert (second["publication"], second["followup_issue_url"]) == ("linked", second_issue["html_url"])
    assert len(case.fake.recent_reads) == int(historical_unavailable)


async def test_a_selector_change_refuses_a_followup_claim_from_an_older_observation(review_case, monkeypatch):
    case = review_case
    for issue in case.fake.labelled["a1"]:
        issue["labels"].append({"name": "corrected"})
    review = await _opened(case)
    verdict = _visual_verdict(verdict="missing", findings=[
        {"element": "Empty state", "kind": "missing", "severity": "major", "detail": "No empty state appears."},
    ])
    response = await case.client.post(f"{_PATH}/{review['id']}/verdict", json=verdict, headers=case.verifier)
    assert response.status_code == 200
    original = case.campaign.selector
    destination = design._destination

    async def correct_after_destination_read(*args):
        found = await destination(*args)
        await campaigns.adjust_selector(case.db, case.campaign_id, selector="label:corrected",
                                        expected_selector=original, actor=audit.derive_actor(actor_kind="operator"))
        return found

    with monkeypatch.context() as hook:
        hook.setattr(design, "_destination", correct_after_destination_read)
        with pytest.raises(design.DesignReviewError, match="design_review_context_changed"):
            await design.reconcile_scope(case.db, case.scope.id, case.fake)
    (finding,) = (await design.review_evidence(case.db, case.campaign_id))[0]["findings"]
    assert finding["publication"] == "pending" and case.fake.created == []
    await design.reconcile_scope(case.db, case.scope.id, case.fake)
    created, = case.fake.created
    assert created["labels"] == [{"name": "corrected"}]


def _finish_path(case):
    return f"/api/v1/agent-teams/campaigns/{case.campaign_id}/finish"


_MISSING_ELEMENT = {"element": "Empty state", "kind": "missing", "severity": "major", "detail": "No empty state appears."}


@pytest.mark.parametrize(("state", "reason"), [
    ("missing_verdict", "design_verdict_required"),
    ("stale_verdict", "design_verdict_required"),
    ("unlinked", "design_followup_unlinked"),
    ("open", "design_followup_open"),
    ("unreadable", "design_followup_unavailable"),
    ("changed_while_staging", None),
])
async def test_finish_refuses_without_current_design_evidence(review_case, state, reason, monkeypatch):
    case = review_case
    review = await _opened(case)
    if state != "missing_verdict":
        payload = _visual_verdict()
        if state in {"unlinked", "open", "unreadable"}:
            payload.update(verdict="missing", findings=[_MISSING_ELEMENT])
        recorded = await case.client.post(f"{_PATH}/{review['id']}/verdict", headers=case.verifier, json=payload)
        assert recorded.status_code == 200, recorded.text
    if state == "stale_verdict":
        case.items[0].last_verified_sha = "b" * 40
        await case.db.commit()
    if state in {"open", "unreadable"}:
        await design.reconcile_scope(case.db, case.scope.id, case.fake)
    if state == "unreadable":
        case.fake.labelled["a1"].remove(case.fake.created[0])

        async def unreadable_issue(*_args, **_kwargs):
            raise httpx.ReadTimeout("GitHub issue was unreadable")

        monkeypatch.setattr(case.fake, "get_issue", unreadable_issue, raising=False)
    if state == "changed_while_staging":
        build_snapshot = snapshots.build_snapshot

        async def replace_delivery(*args, **kwargs):
            snapshot = await build_snapshot(*args, **kwargs)
            case.items[0].last_verified_sha = "b" * 40
            return snapshot

        monkeypatch.setattr(snapshots, "build_snapshot", replace_delivery)

    preview = await case.client.get(_finish_path(case), headers=_OPERATOR)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    blockers = body.get("design_blockers", [])
    if reason:
        blocker, = blockers
        assert (blocker["repo"], blocker["source_issue_number"], blocker["reason"]) == ("o/a1", 10, reason)
        if state in {"unlinked", "open", "unreadable"}:
            assert blocker["finding"]["element"] == "Empty state"
    else:
        assert blockers == []
    refused = await case.client.post(_finish_path(case), headers=_OPERATOR, json={
        "confirm": "FINISH", "expected_open_issues": [[row["repo"], row["issue_number"]] for row in body["open_issues"]],
    })
    assert refused.status_code == 409, refused.text
    if reason:
        assert refused.json()["detail"]["code"] == "campaign_finish_design_blocked"
    else:
        assert refused.json()["detail"] == "campaign_finish_preview_changed"
    await case.db.refresh(case.campaign)
    assert case.campaign.status == "active"
    assert await finish.staged_snapshot(case.db, case.campaign_id) is None


async def _accept_undelivered_for_finish(case, reason):
    pending = case.items[1]
    pending.dispatch_status = "dispatched"
    case.fake.labelled["a1"][1]["state"] = "open"
    await case.db.commit()
    preview = await case.client.get(_finish_path(case), headers=_OPERATOR)
    assert preview.status_code == 200, preview.text
    blocker, = preview.json()["design_blockers"]
    assert blocker["reason"] == "design_delivery_pending"
    delivery = blocker["delivery"]
    url = f"/api/v1/agent-teams/campaigns/{case.campaign_id}/design-delivery/{case.scope.id}/10/accept"
    payload = {"feature_digest": delivery["feature_digest"], "reason": reason}
    refused = await case.client.post(url, headers=_OPERATOR | case.verifier, json=payload)
    assert refused.status_code == 403
    blank = await case.client.post(url, headers=_OPERATOR, json=payload | {"reason": " "})
    assert blank.status_code == 422
    assert (await case.client.post(url, headers=_OPERATOR, json=payload)).status_code == 200
    assert (await case.client.post(url, headers=_OPERATOR, json=payload)).status_code == 200
    different = await case.client.post(url, headers=_OPERATOR, json=payload | {"reason": "Different reason"})
    assert different.status_code == 409 and different.json()["detail"] == "design_delivery_already_accepted"

    # A recorded decision neither follows a changed generation nor replaces a verdict after delivery.
    await case.db.refresh(pending)
    original_head = pending.last_verified_sha
    pending.last_verified_sha = "b" * 40
    await case.db.commit()
    changed = await case.client.get(_finish_path(case), headers=_OPERATOR)
    changed_blocker, = changed.json()["design_blockers"]
    assert changed_blocker["delivery"]["feature_digest"] != delivery["feature_digest"]
    stale = await case.client.post(url, headers=_OPERATOR, json=payload)
    assert stale.status_code == 409 and stale.json()["detail"] == "design_review_context_changed"
    await case.db.refresh(pending)
    pending.last_verified_sha = original_head
    pending.dispatch_status = "merged"
    await case.db.commit()
    delivered = await case.client.get(_finish_path(case), headers=_OPERATOR)
    delivered_blocker, = delivered.json()["design_blockers"]
    assert delivered_blocker["reason"] == "design_verdict_required"
    pending.dispatch_status = "dispatched"
    await case.db.commit()


@pytest.mark.parametrize("resolution", ["accepted", "closed", "legacy_closed", "delivery_accepted"])
async def test_finish_freezes_current_design_evidence_after_resolution(review_case, resolution):
    case = review_case
    if resolution == "legacy_closed":
        case.fake.labelled["a1"].append(_issue("a1", 4, "closed"))
        case.db.add(GithubWorkItem(scope_id=case.scope.id, issue_number=4, issue_title="Legacy member",
                                   issue_url="https://github.com/o/a1/issues/4", github_updated_at=case.items[0].github_updated_at,
                                   dispatch_status="merged", pr_number=14, design_reference_observed=False))
        await case.db.commit()
    reason = "The old layout is intentional for the current release."
    if resolution == "delivery_accepted":
        await _accept_undelivered_for_finish(case, reason)
    else:
        review = await _opened(case)
        payload = _visual_verdict() if resolution == "legacy_closed" else _visual_verdict(
            verdict="missing", findings=[_MISSING_ELEMENT],
        )
        recorded = await case.client.post(f"{_PATH}/{review['id']}/verdict", headers=case.verifier, json=payload)
        assert recorded.status_code == 200, recorded.text
        await design.reconcile_scope(case.db, case.scope.id, case.fake)
    if resolution == "accepted":
        _, = case.fake.created
        source, = await design.review_evidence(case.db, case.campaign_id)
        finding, = source["findings"]
        url = f"/api/v1/agent-teams/campaign-design-findings/{finding['id']}/accept"
        accepted = await case.client.post(url, headers=_OPERATOR, json={"reason": reason})
        assert accepted.status_code == 200, accepted.text
    elif resolution == "closed":
        case.fake.created[0]["state"] = "closed"

    preview = await case.client.get(_finish_path(case), headers=_OPERATOR)
    assert preview.status_code == 200 and not preview.json().get("design_blockers"), preview.text
    notes = preview.json().get("design_review_notes")
    if resolution == "legacy_closed":
        assert notes == [{"repo": "o/a1", "issue_number": 4, "kind": "closed_without_reference", "acceptance_reason": None}]
    if resolution == "delivery_accepted":
        assert notes == [{"repo": "o/a1", "issue_number": 10, "kind": "delivery_accepted", "acceptance_reason": reason}]
    open_issues = [[row["repo"], row["issue_number"]] for row in preview.json()["open_issues"]]
    if resolution == "delivery_accepted":
        assert open_issues == [["o/a1", 2]]
    started = await case.client.post(_finish_path(case), headers=_OPERATOR,
                                     json={"confirm": "FINISH", "expected_open_issues": open_issues})
    assert started.status_code == 200, started.text
    frozen = await case.client.post(f"{_finish_path(case)}/freeze-now", headers=_OPERATOR)
    assert frozen.status_code == 200, frozen.text
    body = frozen.json()
    assert body["design_review_notes"] == notes
    reviews = body["design_reviews"]
    if resolution == "delivery_accepted":
        assert reviews is None
        assert [[row["repo"], row["issue_number"]] for row in body["early_open_issues"]] == open_issues
    else:
        evidence, = reviews
        assert (evidence["repo_owner"], evidence["repo_name"], evidence["verdict"], evidence["reviewed_head_sha"]) == (
            "o", "a1", payload["verdict"], _HEAD,
        )
        if resolution == "legacy_closed":
            assert evidence["findings"] == []
        else:
            finding, = evidence["findings"]
            assert finding["followup_issue_number"] == case.fake.created[0]["number"]
            assert finding["acceptance_reason"] == (reason if resolution == "accepted" else None)
            case.fake.created[0]["state"] = "open"
    recomputed = await case.client.post(f"/api/v1/agent-teams/campaigns/{case.campaign_id}/snapshot/recompute",
                                        headers=_OPERATOR)
    assert recomputed.status_code == 204, recomputed.text
    latest = await snapshots.latest(case.db, case.campaign_id)
    assert latest.payload["design_reviews"] == reviews
    assert latest.payload["design_review_notes"] == notes
