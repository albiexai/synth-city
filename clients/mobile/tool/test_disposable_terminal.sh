#!/usr/bin/env bash
# Observe the existing synthetic pane only. Do not start a session, send keys,
# capture a pane, or print/cache any output or terminal grant.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${EMULATOR:?Use the serial of a disposable emulator}"
: "${E2E_ROOT:?Supply the local private root used by scripts/e2e-instance.sh}"
port=${E2E_PORT:-18765}
[[ $EMULATOR =~ ^emulator-[0-9]+$ && $port =~ ^[1-9][0-9]{0,4}$ && $port -le 65535 ]] || exit 2
root=$(realpath "$E2E_ROOT")
[[ -f $root/.deck-e2e-root && -O $root && -S $root/tmux/deck-e2e.sock ]] || { echo 'No private seeded tmux server at E2E_ROOT.' >&2; exit 2; }
origin=http://127.0.0.1:$port
get() { curl --fail --silent --show-error --noproxy '*' "$origin$1"; }
get /health | jq -e --arg root "$root" '.test_instance.root == $root' >/dev/null || { echo 'Controller does not match the disposable root.' >&2; exit 2; }
item=$(get '/api/v1/factory/work-items?category=attention' | jq -ce '.items[0] | {id:.item.id,team:.team.id,slot:.owner.slot_id} | select(all(.[];type == "number" and . > 0))')
get /api/v1/agent-bridge/sessions | jq -e --argjson item "$item" '[.sessions[] | select(.team_preset_id == $item.team and .team_slot_id == $item.slot and (.status == "active" or .status == "idle"))] | length == 1' >/dev/null || { echo 'Expected exactly one seeded owner pane.' >&2; exit 2; }
adb -s "$EMULATOR" reverse tcp:18765 tcp:"$port"
flutter test --no-pub integration_test/terminal_test.dart -d "$EMULATOR" --dart-define="TERMINAL_FIXTURE_ITEM=$(jq -er .id <<<"$item")"
