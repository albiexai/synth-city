#!/usr/bin/env bash
# Use only with a fresh emulator and scripts/e2e-instance.sh E2E_SIGNIN=1.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${EMULATOR:?Set EMULATOR to the disposable emulator serial}"
[[ "$EMULATOR" =~ ^emulator-[0-9]+$ ]] || exit 2
port=${E2E_PORT:-18765}
[[ "$port" =~ ^[1-9][0-9]{0,4}$ && "$port" -le 65535 ]] || exit 2
read_local() { curl --fail --silent --show-error --noproxy '*' "http://127.0.0.1:$port$1"; }
read_local /health | jq -e '(.test_instance | type) == "object"' >/dev/null
read_local /api/v1/auth/status | jq -e '.signin_enabled and .device_flow_enabled' >/dev/null
adb -s "$EMULATOR" reverse tcp:18765 tcp:"$port"
trap 'adb -s "$EMULATOR" reverse --remove tcp:18765' EXIT
flutter test integration_test/device_sign_in_test.dart -d "$EMULATOR" --dart-define=DISPOSABLE_SIGNIN=true
