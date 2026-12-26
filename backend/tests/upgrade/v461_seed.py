"""Runs in a child process, with the pinned v4.6.1 source or with the current one: ``v461_seed.py STEP``.

Every item goes through the dispatch code of the imported version. Simulated are the panes, the worktree commands,
the providers and the Mail that fails. No network, no process, a temporary HOME.
"""
import asyncio
from datetime import datetime
import inspect
import json
import socket
import subprocess
import sys
from types import SimpleNamespace


def refuse(*_args, **_kwargs):
    raise OSError("This fixture has no network and starts no process")


socket.socket.connect = socket.socket.connect_ex = refuse
subprocess.Popen = asyncio.create_subprocess_exec = refuse

from sqlalchemy import null, select, update  # noqa: E402

from app.database import AsyncSessionLocal, engine, init_db  # noqa: E402
from app.models.database import (  # noqa: E402
    AgentPaneBinding, AgentTeamPreset, AgentTeamSlot, GithubWorkItem, GithubWorkspace, MailExternalActor, MailMessage,
    MailTeamMember, TeamGithubScope,
)
from app.models.schemas import AgentTeamLaunchPlan, AgentTeamLaunchPlanItem  # noqa: E402
from app.services import agent_mail_service as mail_module, agent_team_service as team_module  # noqa: E402
from app.services import github_coordination_service as coordination  # noqa: E402
from app.services.github_dispatch_service import github_dispatch_service as dispatch  # noqa: E402
from app.services.github_workspace_service import github_workspace_service as workspaces  # noqa: E402

mail, teams = mail_module.agent_mail_service, team_module.agent_team_service
PANE = {"pid": 4242, "pane_proc_start": "77", "tmux_target": "fixture:0.0", "session_name": "fixture"}


class Stopped(BaseException):
    """The controller ends here. No handler of the dispatch code may catch it."""


def simulate():
    async def nothing(*_args, **_kwargs):
        return None

    async def runner(_args):
        return 0, ""

    async def ready():
        return SimpleNamespace()

    for name in ("reset_workspace", "configure_dispatch_worktree", "validate_app_remote"):
        setattr(workspaces, name, nothing)
    workspaces._runner = runner
    dispatch._available_memory_mb = lambda: 999_999
    dispatch._resolve_pane_pid = lambda _target: None
    mail_module.discover_agent_sessions = team_module.discover_agent_sessions = lambda: []
    mail.auto_nudge_members = nothing
    team_module.read_proc_stat = lambda pid: (1, "77") if pid == 4242 else None
    team_module.agent_mail_install_service.get_install_status = ready


async def add(db, number, *, label="area:backend"):
    """A team, a repository and one ready issue for one case, so that no case waits for another."""
    preset = AgentTeamPreset(name=f"T{number}", description="", created_by="t")
    db.add(preset)
    await db.flush()
    slots = [AgentTeamSlot(
        preset_id=preset.id, position=position, display_name=name, provider="codex-cli", repo_id=f"r{number}",
        repo_path=f"/tmp/r{number}", repo_name=f"r{number}", launch_mode="plain", launch_options={}, enabled=True,
        area_labels=labels, expertise=name,
    ) for position, (name, labels) in enumerate((("Leader", None), ("Backend", [label])))]
    db.add_all(slots)
    await db.flush()
    preset.leader_slot_id = slots[0].id
    scope = TeamGithubScope(preset_id=preset.id, repo_owner="o", repo_name=f"r{number}", repo_path=f"/tmp/r{number}",
                            base_ref="origin/master")
    db.add(scope)
    await db.flush()
    db.add(GithubWorkspace(scope_id=scope.id, path=f"/tmp/r{number}-ws"))
    await db.commit()
    return await issue(db, scope, number)


async def issue(db, scope, number):
    item = GithubWorkItem(scope_id=scope.id, issue_number=number, issue_title="x", issue_url="u",
                          github_updated_at=datetime.utcnow(), dispatch_status="pending")
    db.add(item)
    await db.commit()
    return item


async def poll(item_id, *, brief="fails", launch="spawn", details=None, refused=False):
    """One dispatch of one item. ``brief``: stored, fails, or stored and then stopped. ``launch``: its result.

    ``refused``: while the worktree is prepared, a person switches the repository off, or in v4.7 sets an operator hold.
    The item keeps the attempt and waits. In v4.7 any other refusal gives the attempt back.
    """
    send = mail.send_direct_message
    plan, spawn = teams.plan_launch, team_module.spawn_session

    async def sending(*args, **kwargs):
        if brief == "fails":
            raise RuntimeError("no Mail")
        message = await send(*args, **kwargs)
        if brief == "stop after":
            raise Stopped
        return message

    async def planned(db, preset_id, request=None, **_kwargs):
        if launch == "stop":
            raise Stopped
        if launch == "unknown":
            raise RuntimeError("no answer")
        slot = await db.get(AgentTeamSlot, request.slot_ids[0])
        entry = AgentTeamLaunchPlanItem(
            slot_id=slot.id, slot_name=slot.display_name, provider=slot.provider, repo_id=slot.repo_id,
            repo_path=slot.repo_path, repo_name=slot.repo_name, action="reuse" if launch == "reuse" else "spawn",
            status="ready", matching_session=PANE if launch == "reuse" else None)
        return AgentTeamLaunchPlan(preset_id=preset_id, preset_name="T", plan_hash="h",
                                   generated_at=datetime.utcnow(), can_launch=True, items=[entry])

    def spawned(*_args, **_kwargs):
        if launch == "spawn fails":
            raise RuntimeError("no session")
        return {"session_name": "fixture", "tmux_target": "fixture:0.0", "pane_pid": None}

    configure = workspaces.configure_dispatch_worktree

    async def switch(enabled):
        async with AsyncSessionLocal() as other:
            scope_id = select(GithubWorkItem.scope_id).where(GithubWorkItem.id == item_id).scalar_subquery()
            await other.execute(update(TeamGithubScope).where(TeamGithubScope.id == scope_id).values(enabled=enabled))
            await other.commit()

    gated = "gate_round" in inspect.signature(dispatch.dispatch_pending).parameters
    hold_code = coordination.hold_code

    async def configured(*_args, **_kwargs):
        if refused and gated:
            coordination.hold_code = lambda: "operator_hold"
        else:
            await switch(not refused)

    workspaces.configure_dispatch_worktree = configured
    mail.send_direct_message = sending
    teams.plan_launch, team_module.spawn_session = planned, spawned
    try:
        async with AsyncSessionLocal() as db:
            item = await db.get(GithubWorkItem, item_id)
            scope = await db.get(TeamGithubScope, item.scope_id)
            slots = list((await db.scalars(select(AgentTeamSlot).where(
                AgentTeamSlot.preset_id == scope.preset_id).order_by(AgentTeamSlot.position))).all())
            if launch == "reuse":
                await db.merge(AgentPaneBinding(id=1, pane_pid=4242, pane_proc_start="77", slot_id=slots[1].id,
                                                preset_id=scope.preset_id, tmux_target="fixture:0.0"))
                await db.commit()
            labels = {item.issue_number: ["area:backend"]}
            if gated:
                from tests.agent_teams.ready_round import dispatch_ready
                await dispatch_ready(db, scope, slots, labels=labels)
            else:  # v4.6.1
                await dispatch.dispatch_pending(
                    db, scope, slots, issue_labels_by_number=labels, issue_details_by_number=details)
    except (Stopped, RuntimeError):
        pass
    finally:
        mail.send_direct_message = send
        teams.plan_launch, team_module.spawn_session = plan, spawn
        workspaces.configure_dispatch_worktree, coordination.hold_code = configure, hold_code
        await switch(True)


async def retry(item_id):
    """What a person does: end the lease, then ask for a retry."""
    async with AsyncSessionLocal() as db:
        item = await db.get(GithubWorkItem, item_id)
        lease = await db.scalar(select(GithubWorkspace).where(GithubWorkspace.leased_item_id == item_id))
        if lease is not None:
            assert await workspaces.force_release_acquisition(
                db, actor_kind="operator", workspace_id=lease.id, scope_id=item.scope_id, item_id=item_id,
                expected_leased_at=lease.leased_at, lease_token=lease.lease_token)
        await dispatch.reset_for_retry(db, item)
        await db.commit()


async def hand_over(item_id):
    async with AsyncSessionLocal() as db:
        item = await db.get(GithubWorkItem, item_id)
        await dispatch._notify_handoff(db, item_id, await db.get(AgentTeamSlot, item.owner_slot_id), None)


async def misleading_mail(item_id):
    """Mail that others wrote with the payload of the factory's Mail, and the factory's Mail with a broken item id."""
    async with AsyncSessionLocal() as db:
        actor = MailExternalActor(actor_key="a", display_name="A", token_hash="none")
        db.add(actor)
        await db.flush()
        member = await db.scalar(select(MailTeamMember.id).limit(1))
        for kind in ("github_dispatch_assignment", "github_dispatch_handoff"):
            for sender, stored_id in (
                ({"sender_type": "member", "sender_member_id": member}, item_id),
                ({"sender_type": "external_actor", "sender_actor_id": actor.id}, item_id),
                ({"sender_type": "director"}, item_id),
                ({"sender_type": null(), "sender_member_id": member}, item_id),
                ({"sender_type": "system"}, "abc"), ({"sender_type": "system"}, 10 ** 20),
            ):
                db.add(MailMessage(body_markdown="b", payload={"kind": kind, "work_item_id": stored_id}, **sender))
        await db.commit()


async def first(items):
    """The cases of a v4.6.1 factory. ``items`` keeps the id of each one by its name."""
    async def case(name, *polls, then_retry=False, label="area:backend"):
        async with AsyncSessionLocal() as db:
            items[name] = (await add(db, 101 + len(items), label=label)).id
        for index, options in enumerate(polls):
            if index:
                await retry(items[name])
            await poll(items[name], **options)
        if then_retry:
            await retry(items[name])

    reused, refused = {"launch": "reuse"}, {"refused": True}
    await case("never prepared", {}, label="area:other")
    await case("stopped before the brief", {"details": {}}, then_retry=True)  # its issue has lost the label
    await case("spawned", {}, then_retry=True)
    await case("reused", reused, then_retry=True)
    await case("reused twice", reused, reused, then_retry=True)
    await case("refused", refused)
    await misleading_mail(items["refused"])
    await case("refused after a reuse", reused, refused)
    await case("stopped in the launch", {"launch": "stop"})
    await case("handed over", {"launch": "stop"})
    await hand_over(items["handed over"])
    await case("failed spawn", {"launch": "spawn fails"})
    await case("mail only", {"brief": "stop after"})
    await case("delivered", {"brief": "stored"})
    for name in ("for v4.7", "for the limit", "for an unknown launch", "for a downgrade"):
        await case(name)
    # The last row of a table without AUTOINCREMENT: SQLite gives its id to the next item.
    await case("reused id", {"brief": "stored", "launch": "reuse"})
    async with AsyncSessionLocal() as db:
        old = await db.get(GithubWorkItem, items["reused id"])
        scope = await db.get(TeamGithubScope, old.scope_id)
        await db.delete(old)
        await db.commit()
        assert (await issue(db, scope, 999)).id == items["reused id"]


async def prepare(items):
    """v4.7 makes an attempt and is refused before the brief."""
    for name in ("for v4.7", "for the limit", "for an unknown launch"):
        await poll(items[name], refused=True)


async def downgrade(items):
    """v4.6.1 runs again on the database that v4.7 has upgraded."""
    await poll(items["for the limit"], launch="stop")
    await poll(items["for an unknown launch"], launch="unknown")
    await poll(items["for a downgrade"])
    await retry(items["for a downgrade"])


async def main(step):
    simulate()
    try:
        with open("items.json") as file:
            items = json.load(file)
    except FileNotFoundError:
        items = {}
    await init_db()
    if step != "start":
        await {"first": first, "prepare": prepare, "downgrade": downgrade}[step](items)
    await engine.dispose()
    with open("items.json", "w") as file:
        json.dump(items, file)


asyncio.run(main(sys.argv[1]))
