#!/usr/bin/env bash
# Use a fresh emulator and two independent scripts/e2e-instance.sh E2E_SIGNIN=1 hosts.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${EMULATOR:?Set EMULATOR to the disposable emulator serial}"
[[ "$EMULATOR" =~ ^emulator-[0-9]+$ ]] || exit 2
first=${E2E_PORT:-18765}
second=${E2E_SECOND_PORT:-18766}
[[ "$first" != "$second" ]] || exit 2
read_local() {
  curl --disable --fail --silent --max-time 10 --noproxy '*' "http://127.0.0.1:$1$2"
}
for port in "$first" "$second"; do
  [[ "$port" =~ ^[1-9][0-9]{0,4}$ && "$port" -le 65535 ]] || exit 2
  if ! read_local "$port" /health | jq -e '(.test_instance | type) == "object"' >/dev/null 2>&1 ||
     ! read_local "$port" /api/v1/auth/status | jq -e '.signin_enabled == true and .device_flow_enabled == true' >/dev/null 2>&1; then
    echo 'Refusing a host without a disposable sign-in fixture.' >&2
    exit 2
  fi
done

# Never replace a mapping from another journey. Clean up even if the second
# forward fails or the test is interrupted.
mapped=()
cleanup() {
  for device_port in "${mapped[@]}"; do
    adb -s "$EMULATOR" reverse --remove "tcp:$device_port" || true
  done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
map_origin() {
  adb -s "$EMULATOR" reverse --no-rebind "tcp:$1" "tcp:$2"
  mapped+=("$1")
}
map_origin 18765 "$first"
map_origin 18766 "$second"
flutter test integration_test/device_sign_in_test.dart -d "$EMULATOR" --dart-define=DISPOSABLE_SIGNIN=true
