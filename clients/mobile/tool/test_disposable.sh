#!/usr/bin/env bash
# Run from any directory with the repository's seeded E2E controller on loopback.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${EMULATOR:?Set EMULATOR to the disposable emulator serial from adb devices}"
if [[ ! "$EMULATOR" =~ ^emulator-[0-9]+$ ]]; then
  echo 'Refusing a non-emulator device.' >&2
  exit 2
fi
origin=http://127.0.0.1:18765
read_local() { curl --fail --silent --show-error --noproxy '*' "$origin$1"; }
read_local /health | jq -e '(.test_instance | type) == "object"' >/dev/null || {
  echo 'Refusing a controller that does not report a test instance.' >&2
  exit 2
}
factory=/api/v1/factory
teams=/api/v1/agent-teams/presets
counts=$(read_local "$factory/overview" | jq -ce .counts)
id=$(read_local "$factory/work-items?category=attention" | jq -er '.items[0].item.id')
item=$(read_local "$factory/work-items/$id" | jq -ce '.work_item | {category,id:.item.id,title:.item.issue_title,issue:.item.issue_number,pr:.item.pr_number,owner:.owner.name,teamId:.team.id,teamName:.team.name}')
roster=$(read_local "$teams" | jq -ce '[.presets[] | {id,name}]')
bound=$(jq -er '.[] | select(.name == "Release crew") | .id' <<<"$roster")
unbound=$(jq -er '.[] | select(.name == "Quiet team") | .id' <<<"$roster")
supervisor=$(read_local "$teams/$bound/summary" | jq -ce '.supervisor_observation | select(.actor_id != null) | {status,actor_id,name:.address.display_name,checked_at,next_check_at,note}')
read_local "$teams/$unbound/summary" | jq -e '.supervisor_observation.status == "none"' >/dev/null
adb -s "$EMULATOR" reverse tcp:18765 tcp:18765
flutter test integration_test/overview_test.dart -d "$EMULATOR" \
  --dart-define="EXPECTED_COUNTS=$counts" --dart-define="EXPECTED_ITEM=$item" \
  --dart-define="EXPECTED_TEAMS=$roster" --dart-define="BOUND_TEAM=$bound" \
  --dart-define="UNBOUND_TEAM=$unbound" --dart-define="EXPECTED_SUPERVISOR=$supervisor"
