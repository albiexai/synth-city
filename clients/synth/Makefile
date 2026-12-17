OUT ?= dist
VERSION ?= dev
BUILD = CGO_ENABLED=0 go build -trimpath -ldflags '-s -w -X main.version=$(VERSION)'

.PHONY: build test release

build:
	@mkdir -p "$(OUT)"
	$(BUILD) -o "$(OUT)/synth" ./cmd/synth

test:
	go test ./...

# Build every release artifact locally; this target does not publish or tag a repository.
# All targets are pure Go (CGO_ENABLED=0), so one Linux host builds them all.
release: override VERSION := $(shell awk 'NR == 1 && $$0 ~ /^[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?(\+[A-Za-z0-9.]+)?$$/ { v = $$0 } END { if (NR == 1) print v }' ../../VERSION 2>/dev/null)
release:
	@test -n "$(VERSION)" || { echo "Invalid repository VERSION for TUI release." >&2; exit 1; }
	@mkdir -p "$(OUT)"
	GOOS=linux GOARCH=amd64 $(BUILD) -o "$(OUT)/synth-linux-amd64" ./cmd/synth
	GOOS=linux GOARCH=arm64 $(BUILD) -o "$(OUT)/synth-linux-arm64" ./cmd/synth
	GOOS=darwin GOARCH=amd64 $(BUILD) -o "$(OUT)/synth-darwin-amd64" ./cmd/synth
	GOOS=darwin GOARCH=arm64 $(BUILD) -o "$(OUT)/synth-darwin-arm64" ./cmd/synth
	cd "$(OUT)" && sha256sum synth-linux-amd64 synth-linux-arm64 synth-darwin-amd64 synth-darwin-arm64 > SHA256SUMS
