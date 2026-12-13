#!/bin/sh
set -eu
export REDIS_PASSWORD=$(head -c32 /dev/urandom | sha256sum | cut -d' ' -f1)
export REDISCLI_AUTH=$REDIS_PASSWORD
start() {
  sh -ec "$1" >/tmp/start.log 2>&1 &
  for i in $(seq 1 30); do
    if redis-cli PING 2>/dev/null | grep -qx PONG; then return; fi
    sleep 1
  done
  exit 1
}
start "$1"
redis-cli SET p2a test EX 60
redis-cli SHUTDOWN
start "$1"
test "$(redis-cli GET p2a)" = test
redis-cli CONFIG GET maxmemory maxmemory-policy appendonly
redis-cli SHUTDOWN
