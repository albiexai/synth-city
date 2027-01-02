export const PROPOSAL_ID = '12345678-1234-4000-8000-123456789abc'
export const SETUP_ID = '12345678-1234-4000-8000-123456789def'
export const HASH = 'a'.repeat(64)
const folder = '/home/factory/synth-city-repositories/Example/long-repository-name-with-a-very-long-path-component/main'

export const PROPOSAL = {
  proposal_id: PROPOSAL_ID, status: 'open', setup_id: null, actor_id: 9, session_id: 12, source_team_id: 7,
  expires_in_seconds: 1800,
  request: { repo_owner: 'Example', repo_name: 'Project', base_ref: 'origin/HEAD', repo_path: null,
    team_name: null, harness: 'codex-cli', builders: 2 },
}
export const REPLACEMENT = {
  ...PROPOSAL, proposal_id: '12345678-1234-4000-8000-123456789aaa',
  request: { ...PROPOSAL.request, repo_name: 'New project' },
}
export const PREVIEW = {
  status: 'repairable', checks: { checkout: { status: 'ready', code: 'checkout_available', remedy: 'No action required.' },
    design_label: { status: 'repairable', code: 'label_missing', remedy: 'Setup will create this label.' } },
  deferred: [], plan_hash: HASH,
  plan: {
    format_version: 1, owner_user_id: 1, repo_owner: 'Example', repo_name: 'Project', repository_id: 1234,
    checkout: { path: folder, clone: false, existing: {
      fetch_origin: 'https://github.com/Example/Project.git', push_origin: 'git@github.com:Example/Project.git',
      folder: { device: 1, inode: 2 }, git_folder: { device: 1, inode: 3 },
    } }, base_branch: 'main', base_commit: 'b'.repeat(40),
    dispatch_label: { name: 'Albiex-Synth-City-Ready', create: false },
    design_label: { name: 'albiex-synth-city-design', create: true },
    team_name: 'Project team', harness: 'codex-cli', autonomy_enabled: false,
    roster: [{ display_name: 'Leader', role: 'Leader' }, { display_name: 'Builder 1', role: 'Worker' },
      { display_name: 'Builder 2', role: 'Worker' }, { display_name: 'Reviewer', role: 'verifier' }],
    scope: { merge_policy: 'human', enabled: false, github_auth_mode: 'ambient', max_approval_rounds: 3,
      max_concurrent_dispatched: 1, max_verification_retries: 1, max_auto_merges_per_day: 0,
      max_build_parallelism: 1, builds_out_of_tree: false, dispatch_label: 'Albiex-Synth-City-Ready',
      design_label: 'albiex-synth-city-design' },
    supervisor: { purpose: 'bind_supervisor', actor_id: 9, session_id: 12, source_team_id: 7,
      expected_binding_version: 1, expected_team_context_key: 'team:7:202701020000' },
    reused_records: [{ setup_id: 'previous-setup', step: 'team', team_context_key: 'team:8:202701020001' }],
    computer_changes: [{ kind: 'folder_trust', path: folder }],
  },
}
export const SETUP_DONE = {
  setup_id: SETUP_ID, plan_hash: HASH, status: 'completed',
  completed_steps: ['accepted', 'prepare', 'team', 'leader', 'scope', 'supervisor'],
  last_step: 'supervisor', error_code: null, team_id: 8, leader_slot_id: 1, scope_id: 19, actor_id: 9,
}
