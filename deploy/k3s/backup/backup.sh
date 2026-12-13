#!/bin/bash
set -euo pipefail
umask 077
base=/srv/sub2api-2a
cd "$base/backups"
exec 8>/run/sub2api-2a-export.lock
flock -n 8
k() { /usr/local/bin/k3s kubectl -n sub2api-2a "$@"; }
pg() { k exec pg-0 -- "$@"; }
size=$(pg psql -XAt -U postgres -d p2a -c 'select pg_database_size(current_database())')
[[ $size -gt 0 && $(df -Pk . | awk 'NR==2{print $4}') -gt $((size*3/1024+1048576)) ]]
id=$(date -u +%Y%m%dT%H%M%SZ)
tmp=$(mktemp -d .work.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
(
cd "$tmp"
pg pg_dump -U postgres -d p2a -Fc > p2a.dump
test -s p2a.dump
# --list stops after the archive directory. Consume the rest of stdin so
# kubectl's input stream can finish even for dumps larger than its buffers.
timeout 120s /usr/local/bin/k3s kubectl -n sub2api-2a exec -i pg-0 -- \
  sh -ec 'pg_restore --list; cat >/dev/null' < p2a.dump > toc
grep -q 'TABLE DATA public users' toc
pg psql -XAt -U postgres -d p2a -c 'select filename,checksum from schema_migrations order by filename' > migrations
echo 'PG 18: p2a_app NOSUPERUSER NOCREATEDB NOCREATEROLE owns p2a. Restore into a new database only.' > roles
for group in pg app redis admin; do
 k get secret "p2a-$group" -o jsonpath='{.data}' > "$group.json"
done
test ! -L "$base/app/config.yaml"
test -s "$base/app/config.yaml"
cp "$base/app/config.yaml" config.yaml
cp /etc/sub2api-2a/config.tar config.tar
k get deploy/app-b -o jsonpath='{.spec.template.spec.containers[0].image}' > image
printf '%s\n%s\n' "$id" "$size" > timestamp
sha256sum * > SHA256SUMS
tar -cf - -- * | /usr/local/lib/sub2api-2a/age -R /etc/sub2api-2a/recipient -o archive.age
test -s archive.age
)
test ! -e "$id.age"
mv "$tmp/archive.age" "$id.age"
sha256sum "$id.age" > "$id.sha256"
