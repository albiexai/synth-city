#!/usr/bin/env bash
# Start scripts/e2e-instance.sh in a private mktemp E2E_ROOT with tmux enabled.
# Observe existing synthetic panes only; never send keys, capture pane text,
# request a grant on the host, or read operator credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${EMULATOR:?Use the serial of a disposable emulator}"
: "${E2E_ROOT:?Supply the local private root used by scripts/e2e-instance.sh}"
port=${E2E_PORT:-18765}
[[ $EMULATOR =~ ^emulator-[0-9]+$ && $port =~ ^[1-9][0-9]{0,4}$ && $port -le 65535 ]] || exit 2
root=$(realpath "$E2E_ROOT")
[[ -f $root/.deck-e2e-root && -O $root && -S $root/tmux/deck-e2e.sock ]] || { echo 'No private seeded tmux server at E2E_ROOT.' >&2; exit 2; }
origin=http://127.0.0.1:$port
get() { curl --disable --fail --silent --show-error --noproxy '*' "$origin$1"; }
get /health | jq -e --arg root "$root" '.test_instance.root == $root' >/dev/null || { echo 'Controller does not match the disposable root.' >&2; exit 2; }
# Stock scenarios.py: attention item 1 belongs to Release (1), slot 2 (claude).
# Slot 4 is the team's sole codex pane; its distinct banner catches a mistaken
# fallback to the Work owner, the first team member, or another Claude pane.
team=1
owner=2
member=4
item=$(get '/api/v1/factory/work-items?category=attention' | jq -er \
  --argjson team "$team" --argjson owner "$owner" \
  '[.items[] | select(.item.id == 1 and .team.id == $team and .owner.slot_id == $owner)] | select(length == 1) | .[0].item.id') || {
  echo 'Missing seeded attention item and owner assignment.' >&2; exit 2;
}
get "/api/v1/agent-teams/presets/$team" | jq -e --argjson team "$team" --argjson member "$member" \
  '.id == $team and ([.slots[] | select(.id == $member)] | length == 1 and .[0].preset_id == $team)' >/dev/null || {
  echo 'Missing unique seeded member in the team roster.' >&2; exit 2;
}
get /api/v1/agent-bridge/sessions | jq -e --argjson team "$team" --argjson owner "$owner" --argjson member "$member" \
  'def live($slot): [.sessions[] | select(.team_preset_id == $team and .team_slot_id == $slot and (.status == "active" or .status == "idle"))] | length == 1;
   live($owner) and live($member)' >/dev/null || {
  echo 'Expected one live session per seeded slot on the private controller.' >&2; exit 2;
}
adb -s "$EMULATOR" reverse tcp:18765 tcp:"$port"
flutter test --no-pub integration_test/terminal_test.dart -d "$EMULATOR" \
  --dart-define="TERMINAL_FIXTURE_TEAM=$team" \
  --dart-define="TERMINAL_FIXTURE_MEMBER_SLOT=$member" \
  --dart-define="TERMINAL_FIXTURE_ITEM=$item"
