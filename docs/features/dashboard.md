# Overview

Overview (`/`) is the default home page for work across this backend. Team, repository scope and harness filters are independent of the saved native harness and local project.

## What Overview shows

- **Status line:** runtime mode (`normal`, `recovery_only` or `unknown`), scheduler state, effective intake versus configured enablement, and runtime observation timestamp. Recovery-only mode blocks normal intake; missing evidence stays unknown. Stale and never-polled counts cover eligible polling, not paused or blocked scopes. See [Repositories](/features/repositories).
- **Needs a look: operations:** opens automatically when Synth City detects a self-health finding (reading `GET /api/v1/health/findings`), such as `verifying_after_merge`, `item_skipped`, `admission_missing`, `poll_rolled_back`, `dispatch_round_overdue`, `team_summary_overload` or `campaign_finish_poll_failed`. See [Autonomous GitHub dispatch](/autonomy#stuck-work-and-silent-background-failures).
- **Host problem:** appears only while the computer of the factory has a problem. See [Host monitoring](/guide/host-monitoring).
- **Needs you:** aggregates items that need human review, merge, or operator decisions across matching teams. It also has one row for each dependency problem, such as issues that wait for each other, a cancelled blocker, a missing ready label or a finished dependency. A row opens the work item, or the issue on GitHub when there is no item. The list has at most 64 for each team; **And N more** opens the rest in [Work](/features/work).
- **Teams at a glance:** shows each matching team's active campaign progress (linking directly to its retrospective under **Insights** at `/insights/retrospectives/<campaign_id>`) alongside recently finished campaigns. When a single team with a live campaign is selected, the status tiles below scope to that campaign.
- **Work status tiles:** complete filtered counts across **Needs attention**, **In progress**, **Needs review**, **Queued**, and **Finished**, plus conditional tiles shown whenever non-zero for **Unknown**, **Split**, **Waiting**, and **Deferred**. Selecting a tile opens [Work](/features/work) with the matching filter. Finished is tracking state, not independently reviewed delivery, reliability or time saved. Read failures remain visible rather than becoming zero counts.

## Refresh and next steps

Visible observations refresh periodically. Response and runtime timestamps differ from the last repository poll; loading Overview does not trigger GitHub polling or enable automation. Empty installations keep direct entry points to **Add a repository**, [Teams](/features/agent-teams), [Live sessions](/features/agent-bridge) and [Harnesses](/features/harnesses).

## Native harness settings

The former provider/project dashboard lives under [Harnesses](/features/harnesses): each harness page (`/harnesses/<provider_id>`, with `/harnesses/<provider_id>/summary` redirecting there) shows its grouped native setting tiles and counts. Claude Code has native settings, extensions, history/usage and safety pages; Codex CLI has configuration, MCP, plugins and read-only Plans pages (Codex usage, context and transcript UI pages are unavailable). Native harness views and local project settings do not filter factory work.
