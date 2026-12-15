#!/usr/bin/env bash
# Run from any directory with the repository's seeded E2E controller on loopback.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${EMULATOR:?Set EMULATOR to the disposable emulator serial from adb devices}"
if [[ ! "$EMULATOR" =~ ^emulator-[0-9]+$ ]]; then
  echo 'Refusing a non-emulator device.' >&2
  exit 2
fi
# Keep the app's origin fixed on device; a second disposable instance may
# occupy another loopback port on the host.
port=${E2E_PORT:-18765}
[[ "$port" =~ ^[1-9][0-9]{0,4}$ && "$port" -le 65535 ]] || exit 2
origin=http://127.0.0.1:$port
read_local() { curl --fail --silent --show-error --noproxy '*' "$origin$1"; }
version=$(read_local /health | jq -er 'select((.test_instance | type) == "object") |
  (.version // "Unknown") | select(type == "string" and length <= 64 and test("^[0-9A-Za-z.+-]+$"))') || {
  echo 'Refusing a controller without a test instance or with an invalid version.' >&2
  exit 2
}
factory=/api/v1/factory
teams=/api/v1/agent-teams/presets
factory_name=$(read_local /api/v1/status | jq -er '.instance | if .name_configured then .name else .short_hostname end | select(type == "string" and length > 0)')
counts=$(read_local "$factory/overview" | jq -ce .counts)
id=$(read_local "$factory/work-items?category=attention" | jq -er '.items[0].item.id')
item=$(read_local "$factory/work-items/$id" | jq -ce '.work_item | {category,id:.item.id,title:.item.issue_title,issue:.item.issue_number,pr:.item.pr_number,owner:.owner.name,teamId:.team.id,teamName:.team.name}')
roster=$(read_local "$teams" | jq -ce '[.presets[] | {id,name}]')
bound=$(jq -er '.[] | select(.name == "Release crew") | .id' <<<"$roster")
unbound=$(jq -er '.[] | select(.name == "Quiet team") | .id' <<<"$roster")
supervisor=$(read_local "$teams/$bound/summary" | jq -ce '.supervisor_observation | select(.actor_id != null) | {status,actor_id,name:.address.display_name,checked_at,next_check_at,note}')
member=$(read_local "$teams/$bound" | jq -er '.slots[0].display_name | select(type == "string" and length > 0)')
read_local "$teams/$unbound/summary" | jq -e '.supervisor_observation.status == "none"' >/dev/null
campaign=$(read_local "$factory/campaigns?status=live&limit=1" | jq -c '.campaigns[0]')
if [[ "$campaign" == null ]]; then
  campaign=$(read_local "$factory/campaigns?status=finished&limit=1" | jq -c '.campaigns[0]')
fi
campaign=$(jq -c 'if . == null then null else {id,selector,team:.team.name,merged:.merged.value,scope:.in_scope.value,source:.source.kind,reason:(.merged.reason // .in_scope.reason)} end' <<<"$campaign")
adb -s "$EMULATOR" reverse tcp:18765 tcp:"$port"
flutter test integration_test/overview_test.dart -d "$EMULATOR" \
  --dart-define="EXPECTED_VERSION=$version" \
  --dart-define="EXPECTED_FACTORY=$factory_name" \
  --dart-define="EXPECTED_COUNTS=$counts" --dart-define="EXPECTED_ITEM=$item" \
  --dart-define="EXPECTED_TEAMS=$roster" --dart-define="BOUND_TEAM=$bound" \
  --dart-define="EXPECTED_CAMPAIGN=$campaign" \
  --dart-define="EXPECTED_MEMBER=$member" \
  --dart-define="UNBOUND_TEAM=$unbound" --dart-define="EXPECTED_SUPERVISOR=$supervisor"
