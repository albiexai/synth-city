#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")/.."
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:?Set ANDROID_HOME to the Android SDK}}"
# The SDK's lint launcher manifest includes sdk-common and its dependencies.
exec java -Djava.awt.headless=true -cp "$sdk/cmdline-tools/latest/lib/lint-classpath.jar" \
  tool/GenerateBrand.java "$@"
