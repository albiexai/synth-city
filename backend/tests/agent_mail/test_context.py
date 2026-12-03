"""Injection context builders: state-based, idempotent, short."""
import pytest

from app.models.database import MailTeamMember
from app.models.schemas import MailMessageCreate
from app.services.agent_mail_service import AgentMailService


@pytest.fixture
def svc():
    return AgentMailService()


async def _member(db, repo_id, name, role=None, charter=None):
    member = MailTeamMember(
        identity_key=f"repo:{repo_id}",
        repo_id=repo_id,
        repo_path=f"/tmp/{name}",
        repo_name=name,
        display_name=name,
        role=role,
        charter=charter,
    )
    db.add(member)
    await db.commit()
    await db.refresh(member)
    return member


@pytest.mark.asyncio
async def test_inbox_contexts_name_the_member_and_report_pending_work(db, svc):
    me = await _member(
        db,
        "ra",
        "backend-agent",
        role="backend expert",
        charter="Owns the API",
    )
    other = await _member(db, "rb", "frontend-agent", role="frontend")
    assert await svc.build_prompt_submit_context(db, me.id) is None

    await svc.send_message(
        db,
        MailMessageCreate(
            kind="context_request",
            sender_member_id=other.id,
            recipient_member_id=me.id,
            subject="auth?",
            body_markdown="?",
        ),
    )

    ctx = await svc.build_session_start_context(db, me.id)
    assert 'You are "backend-agent"' in ctx
    assert "backend expert" in ctx
    assert "Owns the API" in ctx
    assert "frontend-agent" in ctx
    assert "1 pending request" in ctx
    assert "synth_city_check_inbox" in ctx
    prompt = await svc.build_prompt_submit_context(db, me.id)
    assert prompt is not None
    assert "1 pending request" in prompt
    assert "synth_city_check_inbox" in prompt
