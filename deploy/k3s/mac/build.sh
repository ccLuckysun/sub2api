#!/bin/bash
# Isolate the macOS socket option in a disposable build tree.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
[[ $(uname -s) == Darwin ]]
out="$HOME/.local/share/sub2api-2a/cache/us2-wireguard"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp go.mod go.sum main.go egress.go.txt "$work/"
cd "$work"
go mod download
go mod verify
go mod vendor
cp egress.go.txt vendor/golang.zx2c4.com/wireguard/conn/egress_darwin.go
go build -mod=vendor -trimpath -o "$out" .
