#!/bin/bash
# bump-version.sh - Sync version across all project files
#
# Usage: ./scripts/bump-version.sh [version]
#   If version is provided, updates VERSION file and syncs to all files
#   If no version provided, reads from VERSION file and syncs to all files
#
# Release order: add the "## [X.Y.Z]" section to CHANGELOG.md first, then run
# this script. It then also regenerates docs/changelog.md. Without that section
# it warns and leaves docs/changelog.md alone; add it and run the script again.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

VERSION_FILE="$PROJECT_ROOT/VERSION"
PACKAGE_JSON="$PROJECT_ROOT/frontend/package.json"
PYPROJECT_TOML="$PROJECT_ROOT/backend/pyproject.toml"
PACKAGE_LOCK="$PROJECT_ROOT/frontend/package-lock.json"
UV_LOCK="$PROJECT_ROOT/backend/uv.lock"
APP_CONFIG="$PROJECT_ROOT/backend/app/config.py"
ANDROID_PUBSPEC="$PROJECT_ROOT/clients/mobile/pubspec.yaml"
ANDROID_APP_VERSION="$PROJECT_ROOT/clients/mobile/lib/app_version.g.dart"
TUI_MAKEFILE="$PROJECT_ROOT/clients/synth/Makefile"
CHANGELOG="$PROJECT_ROOT/CHANGELOG.md"
DOCS_CHANGELOG_SYNC="$PROJECT_ROOT/scripts/sync-docs-changelog.py"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

validate_semver() {
    local version="$1"
    if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.]+)?(\+[a-zA-Z0-9.]+)?$ ]]; then
        log_error "Invalid semantic version: $version"
        log_error "Expected format: MAJOR.MINOR.PATCH (e.g., 1.0.0, 2.1.3-beta)"
        exit 1
    fi
}

# Read the previous release before changing it. The Android label may already
# have the next version name staged, but an explicit release still bumps its code.
PREVIOUS_VERSION=""
if [ -f "$VERSION_FILE" ]; then
    PREVIOUS_VERSION=$(tr -d '[:space:]' < "$VERSION_FILE")
fi
if [ -n "${1:-}" ]; then
    VERSION="$1"
else
    if [ ! -f "$VERSION_FILE" ]; then
        log_error "VERSION file not found at $VERSION_FILE"
        log_error "Usage: $0 <version>"
        exit 1
    fi
    VERSION="$PREVIOUS_VERSION"
fi
validate_semver "$VERSION"

ANDROID_LABEL=""
if [ -d "$PROJECT_ROOT/clients/mobile" ]; then
    ANDROID_LABEL=$(python3 - "$ANDROID_PUBSPEC" "$ANDROID_APP_VERSION" "$VERSION_FILE" "$VERSION" "$PREVIOUS_VERSION" "${1:+write}" <<'PYANDROID'
from pathlib import Path
import re
import sys
import tempfile

pubspec, dart, version_file = map(Path, sys.argv[1:4])
version, previous_version, write_version = sys.argv[4:]

def one_match(pattern, source, field):
    matches = list(re.finditer(pattern, source, re.MULTILINE))
    if len(matches) != 1:
        raise ValueError(f"Expected one readable Android {field}.")
    return matches[0]

def replace_text(source, match, value):
    return source[:match.start(1)] + value + source[match.end(1):]

def write_atomic(path, data):
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".version-") as directory:
        staged = Path(directory) / path.name
        staged.write_bytes(data)
        if path.exists():
            staged.chmod(path.stat().st_mode & 0o777)
        staged.replace(path)

try:
    pubspec_bytes = pubspec.read_bytes()
    dart_bytes = dart.read_bytes()
    pubspec_text, dart_text = pubspec_bytes.decode(), dart_bytes.decode()
    manifest = one_match(r"^version:[ \t]*([^\r\n]*)", pubspec_text, "pubspec version")
    generated = one_match(r"^const appVersion = '([^'\r\n]+)';[ \t]*\r?$", dart_text, "appVersion declaration")
    existing = re.fullmatch(
        r"([0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.]+)?)\+([1-9][0-9]{0,9})([ \t]*(?:[ \t]#.*)?)",
        manifest[1],
    )
    if not existing:
        raise ValueError("Invalid Android version or build number in pubspec.yaml.")
    # SemVer build metadata is separate from the Android build code.
    public_version = version.split("+", 1)[0]
    build = int(existing[2])
    if existing[1] != public_version or version != previous_version:
        build += 1
    if build > 2_100_000_000:
        raise ValueError("Android build number is out of range.")
    label = f"{public_version}+{build}"
    updates = [
        (pubspec, pubspec_bytes, replace_text(pubspec_text, manifest, label + existing[3]).encode()),
        (dart, dart_bytes, replace_text(dart_text, generated, label).encode()),
    ]
    if write_version:
        old_version = version_file.read_bytes() if version_file.exists() else None
        updates.append((version_file, old_version, (version + "\n").encode()))
    written = []
    try:
        for path, before, after in updates:
            if after != before:
                write_atomic(path, after)
                written.append((path, before))
    except OSError:
        for path, before in reversed(written):
            if before is None:
                path.unlink()
            else:
                write_atomic(path, before)
        raise
    print(label)
except (OSError, ValueError) as exc:
    sys.exit(f"Unable to sync Android release metadata: {exc}")
PYANDROID
    )
elif [ -n "${1:-}" ]; then
    echo "$VERSION" > "$VERSION_FILE"
fi

if [ -n "${1:-}" ]; then
    log_info "Updated VERSION file to $VERSION"
else
    log_info "Reading version from VERSION file: $VERSION"
fi

# Update frontend/package.json
if [ -f "$PACKAGE_JSON" ]; then
    # Use a temporary file for sed compatibility across platforms
    if command -v jq &> /dev/null; then
        jq --arg v "$VERSION" '.version = $v' "$PACKAGE_JSON" > "$PACKAGE_JSON.tmp" && mv "$PACKAGE_JSON.tmp" "$PACKAGE_JSON"
    else
        # Fallback to sed if jq is not available
        sed -i.bak "s/\"version\": \"[^\"]*\"/\"version\": \"$VERSION\"/" "$PACKAGE_JSON" && rm -f "$PACKAGE_JSON.bak"
    fi
    log_info "Updated $PACKAGE_JSON to version $VERSION"
else
    log_warn "File not found: $PACKAGE_JSON"
fi

# Update backend/pyproject.toml
if [ -f "$PYPROJECT_TOML" ]; then
    sed -i.bak "s/^version = \"[^\"]*\"/version = \"$VERSION\"/" "$PYPROJECT_TOML" && rm -f "$PYPROJECT_TOML.bak"
    log_info "Updated $PYPROJECT_TOML to version $VERSION"
else
    log_warn "File not found: $PYPROJECT_TOML"
fi

# Update frontend/package-lock.json (root version and the root package entry)
if [ -f "$PACKAGE_LOCK" ]; then
    if command -v jq &> /dev/null; then
        jq --arg v "$VERSION" '.version = $v | .packages[""].version = $v' "$PACKAGE_LOCK" > "$PACKAGE_LOCK.tmp" && mv "$PACKAGE_LOCK.tmp" "$PACKAGE_LOCK"
        log_info "Updated $PACKAGE_LOCK to version $VERSION"
    else
        log_warn "jq not found: update $PACKAGE_LOCK manually"
    fi
else
    log_warn "File not found: $PACKAGE_LOCK"
fi

# Update the backend package entry in backend/uv.lock
if [ -f "$UV_LOCK" ]; then
    sed -i.bak '/^name = "albiex-synth-city-backend"$/{n;s/^version = "[^"]*"/version = "'"$VERSION"'"/;}' "$UV_LOCK" && rm -f "$UV_LOCK.bak"
    log_info "Updated $UV_LOCK to version $VERSION"
else
    log_warn "File not found: $UV_LOCK"
fi

# Update the runtime version reported by the backend
if [ -f "$APP_CONFIG" ]; then
    sed -i.bak "s/^\(    app_version: str = \)\"[^\"]*\"/\1\"$VERSION\"/" "$APP_CONFIG" && rm -f "$APP_CONFIG.bak"
    log_info "Updated $APP_CONFIG to version $VERSION"
else
    log_warn "File not found: $APP_CONFIG"
fi

# Regenerate docs/changelog.md once CHANGELOG.md has the release section
CHANGELOG_STATE="not synced"
if [ -f "$CHANGELOG" ]; then
    if awk -v heading="## [$VERSION]" 'index($0, heading) == 1 { found = 1 } END { exit !found }' "$CHANGELOG"; then
        python3 "$DOCS_CHANGELOG_SYNC"
        CHANGELOG_STATE="synced"
        log_info "Synced docs/changelog.md from CHANGELOG.md"
    else
        log_warn "CHANGELOG.md has no [$VERSION] section, so docs/changelog.md was not synced."
        log_warn "Add the section, then run ./scripts/bump-version.sh again."
    fi
else
    log_warn "File not found: $CHANGELOG"
fi

# Display current versions for verification
echo ""
echo "Current versions:"
echo "  VERSION file:    $(cat "$VERSION_FILE" | tr -d '[:space:]')"
if [ -f "$PACKAGE_JSON" ]; then
    echo "  package.json:    $(grep '"version"' "$PACKAGE_JSON" | head -1 | sed 's/.*"version": "\([^"]*\)".*/\1/')"
fi
if [ -f "$PYPROJECT_TOML" ]; then
    echo "  pyproject.toml:  $(grep '^version' "$PYPROJECT_TOML" | sed 's/version = "\([^"]*\)"/\1/')"
fi
if [ -f "$PACKAGE_LOCK" ] && command -v jq &> /dev/null; then
    echo "  package-lock:    $(jq -r '.version' "$PACKAGE_LOCK")"
fi
if [ -f "$UV_LOCK" ]; then
    # Verify independently of the writer. Missing/duplicate roots or a write
    # that did not take effect must not be announced as a completed sync.
    UV_LOCK_VERSION=$(awk '
        $0 == "name = \"albiex-synth-city-backend\"" {
            matches++
            if (getline <= 0 || $0 !~ /^version = "[^"]*"$/) { invalid = 1; next }
            value = $0
            sub(/^version = "/, "", value)
            sub(/"$/, "", value)
        }
        END {
            if (matches != 1 || invalid) exit 1
            print value
        }
    ' "$UV_LOCK") || { log_error "Expected one readable albiex-synth-city-backend version in $UV_LOCK"; exit 1; }
    if [ "$UV_LOCK_VERSION" != "$VERSION" ]; then
        log_error "$UV_LOCK has version $UV_LOCK_VERSION, expected $VERSION"
        exit 1
    fi
    echo "  uv.lock:         $UV_LOCK_VERSION"
fi

if [ -f "$APP_CONFIG" ]; then
    echo "  config.py:       $(sed -n 's/^    app_version: str = "\(.*\)"/\1/p' "$APP_CONFIG")"
fi
if [ -n "$ANDROID_LABEL" ]; then
    echo "  Android:         $ANDROID_LABEL"
fi
if [ -f "$TUI_MAKEFILE" ]; then
    echo "  TUI:             $VERSION via the VERSION linker flag in make release"
fi
echo "  docs/changelog:  $CHANGELOG_STATE"

log_info "Version sync complete: v$VERSION"
