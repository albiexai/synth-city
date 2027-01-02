OUT ?= dist
VERSION ?= dev

.PHONY: build test

# CGO_ENABLED=0: the program is pure Go. W5 adds the release files.
build:
	@mkdir -p "$(OUT)"
	CGO_ENABLED=0 go build -trimpath -ldflags '-s -w -X main.version=$(VERSION)' -o "$(OUT)/synth-whatsapp" ./cmd/synth-whatsapp

test:
	go vet ./...
	go test -race -count=1 ./...
