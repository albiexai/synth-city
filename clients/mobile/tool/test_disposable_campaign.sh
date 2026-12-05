#!/usr/bin/env bash
# In one terminal (PYTHON must have the backend requirements):
#   export E2E_ROOT=$(mktemp -d /tmp/mobile-campaign.XXXXXXXX)
#   bash tool/test_disposable_campaign.sh --serve
# In another, with that same E2E_ROOT and a disposable EMULATOR serial:
#   bash tool/test_disposable_campaign.sh
# --probe uses anonymous reads only, checking host parity without a device.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${E2E_ROOT:?Supply the private mktemp directory for this campaign journey}"
repo=$(cd ../.. && pwd -P)
root=$(realpath -e "$E2E_ROOT")
helper=$PWD/tool/test_disposable_campaign.py
[[ $root == "$E2E_ROOT" && $(dirname "$root") == /tmp && -O $root && -d $root && $(stat -c %a "$root") == 700 ]] || {
  echo 'Refusing a non-private or non-temporary campaign root.' >&2; exit 2;
}
[[ ${E2E_PORT:-18783} == 18783 ]] || {
  echo 'The campaign journey uses its own loopback port, 18783.' >&2; exit 2;
}
case ${1:-test} in
  --serve)
    # Never extend a running, previously seeded, or user-supplied database.
    [[ -z $(ls -A "$root") ]] || { echo 'Start with an empty private root.' >&2; exit 2; }
    python=${PYTHON:-$repo/backend/venv/bin/python}
    [[ -x $python && $python == /* ]] || { echo 'Supply an absolute backend PYTHON interpreter.' >&2; exit 2; }
    umask 077
    touch "$root/.deck-e2e-root" "$root/.mobile-campaign-fixture"
    # The official launcher runs Python in an allowlisted environment. Extend
    # the stock database and offline backlog before uvicorn starts and the
    # poller copies that backlog. The shared seed and other journeys stay intact.
    {
      printf '#!/usr/bin/env bash\nset -eu\n'
      printf 'if [[ $1 == %q ]]; then\n' "$repo/scripts/e2e/seed.py"
      printf '  %q "$@"\n  exec %q %q --seed %q\nfi\n' "$python" "$python" "$helper" "$root"
      printf 'exec %q "$@"\n' "$python"
    } > "$root/campaign-python"
    chmod 700 "$root/campaign-python"
    export E2E_PORT=18783 E2E_NO_TMUX=1 PYTHON="$root/campaign-python"
    exec bash "$repo/scripts/e2e-instance.sh"
    ;;
  --probe)
    python3 "$helper" --probe "$root" >/dev/null
    echo 'Verified anonymous summary and scoped/all-time Work on the disposable controller.'
    ;;
  test)
    : "${EMULATOR:?Set EMULATOR to the disposable emulator serial}"
    [[ $EMULATOR =~ ^emulator-[0-9]+$ ]] || { echo 'Refusing a non-emulator device.' >&2; exit 2; }
    expected=$(python3 "$helper" --probe "$root")
    adb -s "$EMULATOR" reverse tcp:18765 tcp:18783
    flutter test integration_test/campaign_scope_test.dart -d "$EMULATOR" \
      --dart-define="EXPECTED_CAMPAIGN_JOURNEY=$expected"
    ;;
  *) echo 'Use --serve, --probe, or no arguments for the emulator test.' >&2; exit 2;;
esac
