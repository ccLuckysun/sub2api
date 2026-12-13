#!/bin/bash
# Run only from a verified, private staging directory prepared by bin/host.
set -euo pipefail
umask 077
action=$1 part=$2 asset=$3
state=/var/lib/sub2api-2a-host
base=/srv/sub2api-2a
unit=wg-quick@wg0
. /etc/os-release
[[ $VERSION_ID = 24.04 && $(uname -m) = x86_64 && $(nproc) = 4 ]]
if [[ $action = apply ]]; then
[[ -z $(swapon --show --noheadings) && $(timedatectl show -p NTPSynchronized --value) = yes ]]
[[ $(df --output=avail -k /var | tail -1) -ge 26214400 || -e $state/owner ]]
fi
exec 8>/run/sub2api-2a-host.lock
flock -w 30 8
if [[ ! -e $state ]]; then
  [[ $action = apply && $part = firewall && ! -e /etc/rancher/k3s && ! -e /var/lib/rancher/k3s && ! -e $base && ! -e /etc/wireguard/wg0.conf ]]
  mkdir "$state"; echo "$asset" > "$state/owner"
fi
[[ ! -L $state && $(cat "$state/owner") = "$asset" ]]
dir=$state/$part
mkdir -p "$dir"
put() {
  local src=$1 dst=$2 mode=${3:-600} key
  key=$(echo "$dst" | tr / _)
  [[ ! -L $dst ]] || exit 1
  if [[ -e $dst ]]; then
    [[ -f $dir/$key.sha ]] || { echo "unmanaged file" >&2; exit 1; }
    sha256sum -c "$dir/$key.sha" >/dev/null || exit 1
    cmp -s "$src" "$dst" && return 0
    cp -p "$dst" "$dir/$key.bak"
  fi
  install -D -m "$mode" "$src" "$dst"
  sha256sum "$dst" > "$dir/$key.sha"
}
restore() {
  local dst=$1 key
  key=$(echo "$dst" | tr / _)
  [[ -e $dir/$key.sha ]] || return 0
  sha256sum -c "$dir/$key.sha" >/dev/null || exit 1
  if [[ -e $dir/$key.bak ]]; then
    cp -p "$dir/$key.bak" "$dst"
    sha256sum "$dst" > "$dir/$key.sha"
  else
    mv "$dst" "$dir/$key.retained"
    mv "$dir/$key.sha" "$dir/$key.retained.sha"
  fi
}
case "$action-$part" in
apply-firewall)
  [[ $(sshd -T | grep -E '^(passwordauthentication|kbdinteractiveauthentication|pubkeyauthentication) ' | sort) = $'kbdinteractiveauthentication no\npasswordauthentication no\npubkeyauthentication yes' ]]
  [[ $(ip -4 route show default | awk '{print $5}') = "$(cat public.iface)" ]]
  if [[ -e $dir/applied ]]; then
    cmp network.nft /etc/sub2api-2a/network.nft
    cmp network.service /etc/systemd/system/sub2api-2a-net.service
    systemctl is-active --quiet sub2api-2a-net.service
    nft list table inet sub2api_2a >/dev/null
    exit 0
  fi
  [[ ! -e /etc/sub2api-2a/network.nft && ! -e /etc/systemd/system/sub2api-2a-net.service ]]
  if nft list table inet sub2api_2a >/dev/null 2>&1; then exit 1; fi
  nft list ruleset > "$dir/before.nft"
  ufw status verbose > "$dir/before.ufw"
  nft -c -f network.nft
  install -m700 host.sh "$dir/recover"
  systemd-run --unit=sub2api-2a-firewall-recover --on-active=5m --timer-property=AccuracySec=1s "$dir/recover" restore firewall "$asset"
  systemctl is-active --quiet sub2api-2a-firewall-recover.timer
  put network.nft /etc/sub2api-2a/network.nft
  put network.service /etc/systemd/system/sub2api-2a-net.service 644
  systemctl daemon-reload
  systemctl start sub2api-2a-net.service
  nft list table inet sub2api_2a >/dev/null
  touch "$dir/applied"
  ;;
confirm-firewall)
  [[ -e $dir/applied ]]
  systemctl is-active --quiet sub2api-2a-net.service
  nft list table inet sub2api_2a >/dev/null
  systemctl enable sub2api-2a-net.service
  systemctl stop sub2api-2a-firewall-recover.timer
  touch "$dir/verified"
  ;;
restore-firewall)
  [[ ! -e /var/lib/rancher/k3s/server && ! -e $state/network/applied ]]
  if [[ -e $dir/_etc_systemd_system_sub2api-2a-net.service.sha ]]; then
    systemctl disable --now sub2api-2a-net.service
    restore /etc/systemd/system/sub2api-2a-net.service
  fi
  restore /etc/sub2api-2a/network.nft
  systemctl daemon-reload
  rm -f "$dir/applied" "$dir/verified"
  ;;
apply-network)
  [[ -e $state/firewall/verified && -s /etc/wireguard/p2a.key && -s /etc/wireguard/p2a.pub ]]
  nft list table inet sub2api_2a >/dev/null
  [[ $(wg pubkey < /etc/wireguard/p2a.key) = "$(cat server.pub)" ]]
  { echo '[Interface]'; printf 'PrivateKey = '; cat /etc/wireguard/p2a.key; cat wg0.tail; } > wg0.conf
  if [[ -e $dir/applied ]]; then
    cmp -s wg0.conf /etc/wireguard/wg0.conf
    systemctl is-active --quiet "$unit"
    exit 0
  fi
  [[ ! -e /etc/wireguard/wg0.conf && ! -e /etc/systemd/system/$unit.service.d/20-firewall.conf ]]
  if ip link show wg0 >/dev/null 2>&1 || systemctl is-enabled --quiet "$unit"; then exit 1; fi
  install -m700 host.sh "$dir/recover"
  systemd-run --unit=sub2api-2a-net-recover --on-active=5m --timer-property=AccuracySec=1s "$dir/recover" restore network "$asset"
  systemctl is-active --quiet sub2api-2a-net-recover.timer
  put wg0.conf /etc/wireguard/wg0.conf
  put 20-firewall.conf "/etc/systemd/system/$unit.service.d/20-firewall.conf" 644
  systemctl daemon-reload
  systemctl start "$unit"
  touch "$dir/applied"
  ;;
confirm-network)
  [[ -e $dir/applied && -e $state/firewall/verified ]]
  systemctl is-active --quiet "$unit"
  systemctl enable "$unit"
  systemctl stop sub2api-2a-net-recover.timer
  touch "$dir/verified"
  ;;
restore-network)
  [[ ! -e /var/lib/rancher/k3s/server ]]
  if [[ -e $dir/_etc_wireguard_wg0.conf.sha ]]; then systemctl disable --now "$unit"; fi
  restore /etc/wireguard/wg0.conf
  restore "/etc/systemd/system/$unit.service.d/20-firewall.conf"
  systemctl daemon-reload
  rm -f "$dir/applied" "$dir/verified"
  ;;
apply-k3s)
  systemctl is-active --quiet "$unit"
  [[ -e $state/network/verified ]]
  sha256sum -c checksums
  if [[ ! -e $dir/started ]]; then
    for file in /etc/rancher/k3s /var/lib/rancher/k3s /usr/local/bin/k3s /etc/systemd/system/k3s.service /etc/systemd/system/k3s.service.env; do [[ ! -e $file ]]; done
    touch "$dir/started"
  fi
  put config.yaml /etc/rancher/k3s/config.yaml
  put 10-wireguard.conf /etc/systemd/system/k3s.service.d/10-wireguard.conf 644
  put k3s /usr/local/bin/k3s 755
  if [[ ! -e $dir/applied ]]; then
    INSTALL_K3S_SKIP_DOWNLOAD=true INSTALL_K3S_EXEC=server sh ./install.sh
    touch "$dir/applied"
  fi
  systemctl daemon-reload; systemctl enable --now k3s
  ;;
restore-k3s)
  [[ -e $dir/started ]]
  systemctl stop k3s
  restore /etc/rancher/k3s/config.yaml
  restore /etc/systemd/system/k3s.service.d/10-wireguard.conf
  systemctl daemon-reload
  ;;
apply-storage)
  command -v setpriv >/dev/null
  if [[ ! -e $dir/owned ]]; then
    [[ ! -e $base ]]; mkdir -m 755 "$base"; touch "$dir/owned"
  fi
  [[ ! -L $base ]]
  while read -r name user group mode; do
    dest="$base/$name"
    if [[ ! -e $dest ]]; then
      [[ ! -e $dir/$name ]] || exit 1
      install -d -m "$mode" -o "$user" -g "$group" "$dest"
      stat -c '%d:%i' "$dest" > "$dir/$name"
    fi
    [[ ! -L $dest && $(stat -c '%d:%i' "$dest") = "$(cat "$dir/$name")" && $(stat -c '%u:%g:%a' "$dest") = "$user:$group:$mode" ]]
    # Container IDs need not exist in the host passwd database.
    setpriv --reuid="$user" --regid="$group" --clear-groups --no-new-privs test -w "$dest"
  done < volumes
  ;;
apply-backup)
  [[ -e $state/storage/owned ]]
  sha256sum -c age.sha256
  put age /usr/local/lib/sub2api-2a/age 700
  /usr/local/lib/sub2api-2a/age -R recipient </dev/null >/dev/null
  put recipient /etc/sub2api-2a/recipient
  put backup.sh /usr/local/sbin/sub2api-2a-backup 700
  put metrics.sh /usr/local/sbin/sub2api-2a-metrics 700
  put config.tar /etc/sub2api-2a/config.tar
  for task in backup metrics; do
    for ext in service timer; do
      file=sub2api-2a-$task.$ext
      put "$file" "/etc/systemd/system/$file" 644
    done
  done
  systemctl daemon-reload
  systemctl enable --now sub2api-2a-{backup,metrics}.timer
  ;;
restore-backup)
  for task in backup metrics; do
    systemctl disable --now "sub2api-2a-$task.timer"
    for ext in service timer; do restore "/etc/systemd/system/sub2api-2a-$task.$ext"; done
    restore "/usr/local/sbin/sub2api-2a-$task"
  done
  restore /usr/local/lib/sub2api-2a/age
  restore /etc/sub2api-2a/recipient
  restore /etc/sub2api-2a/config.tar
  systemctl daemon-reload
  ;;
*) exit 2;;
esac
