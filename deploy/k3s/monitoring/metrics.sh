#!/bin/bash
set -euo pipefail
cd /srv/sub2api-2a/metrics
tmp=$(mktemp .sample.XXXXXX)
trap 'rm -f "$tmp"' EXIT
k() { /usr/local/bin/k3s kubectl -n sub2api-2a exec "$@"; }
{
  printf 'p2a_pg_connections '
  k pg-0 -- psql -XAt -U postgres -d p2a -c "select count(*) from pg_stat_activity where backend_type='client backend'"
  k redis-0 -- sh -ec 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw INFO all' | tr -d '\r' | awk -F: '
    /^used_memory:/{print "p2a_redis_memory",$2}
    /^evicted_keys:/{print "p2a_redis_evictions",$2}
    /^errorstat_OOM:/{split($2,a,"=");oom=a[2]}
    END{print "p2a_redis_oom",oom+0}'
  last=$(find ../backups -maxdepth 1 -name '*.sha256' -printf '%T@\n' | sort -n | tail -1)
  echo "p2a_backup_timestamp ${last:-0}"
  crt=$(find ../caddy/production -name 'p2a.xiaohust.dpdns.org.crt' 2>/dev/null | head -1 || true)
  if [[ -n $crt ]]; then
    end=$(openssl x509 -in "$crt" -enddate -noout)
    echo "p2a_cert_expiry $(date -d "${end#*=}" +%s)"
  fi
} > "$tmp"
chmod 644 "$tmp"
mv "$tmp" p2a.prom
