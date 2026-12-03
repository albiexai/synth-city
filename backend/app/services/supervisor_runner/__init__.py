"""Private controller-side Supervisor lifecycle. No operator launch routes are registered."""
from uuid import UUID


def unit_name(run_id: str) -> str:
    return f'synth-supervisor-{UUID(run_id).hex}.service'
