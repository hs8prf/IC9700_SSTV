#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 || $# -ne 2 ]]; then
    echo 'Usage: sudo bash enable-lan.sh PI_IPV4 LAN_CIDR' >&2
    exit 1
fi
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
address=$1
subnet=$2
python3 - "$address" "$subnet" <<'PY'
from ipaddress import IPv4Address, IPv4Network
import sys

address = IPv4Address(sys.argv[1])
network = IPv4Network(sys.argv[2])
if address not in network or network.prefixlen < 16:
    raise SystemExit('Enter the IPv4 and CIDR of the local network')
PY
if ! ip -o -4 addr show | awk '{print $4}' | cut -d/ -f1 | grep -Fxq "$address"; then
    echo 'The IPv4 address is not assigned to this Pi' >&2
    exit 1
fi

if [[ ! -x /usr/sbin/nginx ]]; then
    # Suppress the package's default HTTP listener during the first install.
    systemctl mask --runtime nginx.service
    trap 'systemctl unmask --runtime nginx.service >/dev/null' EXIT
    apt-get install -y --no-install-recommends --no-upgrade nginx
    systemctl unmask --runtime nginx.service
    trap - EXIT
    systemctl disable nginx.service
fi

install -d -o root -g www-data -m 0750 /etc/sstv-lan
umask 0077
users=/etc/sstv-lan/users
password=''
if [[ ! -s $users ]]; then
    password=$(openssl rand -hex 12)
    hash=$(printf '%s\n' "$password" | openssl passwd -6 -stdin)
    printf 'sstv:%s\n' "$hash" > "$users"
    chgrp www-data "$users"
    chmod 0640 "$users"
    printf 'New dashboard login: sstv / %s\n' "$password"
fi

sed -e "s%@ADDRESS@%$address%g" -e "s%@SUBNET@%$subnet%g" lan-nginx.conf > /etc/sstv-lan/nginx.conf
chgrp www-data /etc/sstv-lan/nginx.conf
chmod 0640 /etc/sstv-lan/nginx.conf
sed "s%@SUBNET@%$subnet%g" sstv-lan.service > /etc/systemd/system/sstv-lan.service
chmod 0644 /etc/systemd/system/sstv-lan.service
systemctl daemon-reload
systemctl enable sstv-lan.service
systemctl restart sstv-lan.service

endpoint="http://$address:8080/api/status"
status=$(curl --retry 5 --retry-connrefused --retry-delay 1 -sS -o /dev/null -w '%{http_code}' "$endpoint")
[[ $status == 401 ]]
if [[ -n $password ]]; then
    printf 'user = "sstv:%s"\n' "$password" | curl --config - -fsS "$endpoint"
fi
printf 'Dashboard: http://%s:8080/\n' "$address"
