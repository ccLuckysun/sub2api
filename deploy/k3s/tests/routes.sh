#!/bin/sh
# No externally reachable listeners. An isolated upstream reports any leaked probe token.
set -eu
caddy run --config /test/Caddyfile >/dev/null 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT
sleep 1
check() {
  actual=$({ printf '%s %s HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n%b\r\n' "$1" "$2" "$3"; sleep 0.15; } | nc -w 3 127.0.0.1 18080 | head -1 | cut -d' ' -f2)
  echo "$1 $2: $actual"
  test "$actual" = "$4"
}
valid="X-Probe-Token: $PROBE_TOKEN\r\n"
check GET /readyz "$valid" 200
check GET /readyz '' 404
check GET /readyz 'X-Probe-Token: invalid\r\n' 404
check POST /readyz "$valid" 404
check GET /readyz "$valid$valid" 404
check GET /readyz/ "$valid" 404
check GET /livez '' 404
check GET /metrics '' 404
check GET /setup/status '' 404
check GET /%72eadyz "$valid" 404
check GET //readyz "$valid" 404
check GET / "$valid" 200
