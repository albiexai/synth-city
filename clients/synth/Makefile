OUT ?= dist
VERSION ?= dev
BUILD = CGO_ENABLED=0 go build -trimpath -ldflags '-s -w -X main.version=$(VERSION)'

.PHONY: build test release

build:
	@mkdir -p "$(OUT)"
	$(BUILD) -o "$(OUT)/synth" ./cmd/synth

test:
	go test ./...

# Build both artifacts locally; this target does not publish or tag a repository.
release:
	@mkdir -p "$(OUT)"
	GOOS=linux GOARCH=amd64 $(BUILD) -o "$(OUT)/synth-linux-amd64" ./cmd/synth
	GOOS=linux GOARCH=arm64 $(BUILD) -o "$(OUT)/synth-linux-arm64" ./cmd/synth
	cd "$(OUT)" && sha256sum synth-linux-amd64 synth-linux-arm64 > SHA256SUMS
