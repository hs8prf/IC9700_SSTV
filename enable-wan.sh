#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 || ( $# -ne 1 && $# -ne 4 ) ]]; then
    echo 'Usage: sudo bash enable-wan.sh PI_IPV4 [ROUTER_IPV4 EXTERNAL_HTTP_PORT EXTERNAL_HTTPS_PORT]' >&2
    exit 1
fi
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
address=$1
edge=${2:-$address}
http_port=${3:-80}
https_port=${4:-443}
python3 - "$address" "$edge" "$http_port" "$https_port" "$#" <<'PY'
from ipaddress import IPv4Address, IPv4Network
import sys

IPv4Address(sys.argv[1])
edge = IPv4Address(sys.argv[2])
if sys.argv[5] == '1' and not edge.is_global:
    raise SystemExit('A public IPv4 address is required for a publicly trusted IP certificate')
if sys.argv[5] == '4' and not any(edge in IPv4Network(network) for network in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
    raise SystemExit('The HTTP forwarding configuration requires a private router IPv4 address')
ports = [int(port) for port in sys.argv[3:5]]
if ports[0] == ports[1] or not all(1 <= port <= 65535 for port in ports):
    raise SystemExit('HTTP and HTTPS need different valid ports')
PY
if ! ip -o -4 addr show | awk '{print $4}' | cut -d/ -f1 | grep -Fxq "$address"; then
    echo 'The public IPv4 address is not assigned to this Pi' >&2
    exit 1
fi
test -x /usr/sbin/nginx
curl -fsS http://127.0.0.1:8080/api/status >/dev/null

if ! id sstv-wan >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin sstv-wan
fi
install -d -o root -g sstv-wan -m 0750 /etc/sstv-wan
umask 0077
tls=()
if [[ $# -eq 1 ]]; then
    install -o root -g root -m 0755 wan-cert.sh /opt/sstv/wan-cert.sh
    /opt/sstv/wan-cert.sh "$address"
else
    cert=/etc/sstv-wan/fullchain.pem
    key=/etc/sstv-wan/privkey.pem
    if [[ ! -s $cert || ! -s $key ]] || ! openssl x509 -in "$cert" -noout -checkend 86400 ||
            ! openssl x509 -in "$cert" -noout -checkip "$edge" | grep -Fq 'does match'; then
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc -days 365 \
            -subj "/CN=$edge" -addext "subjectAltName=IP:$edge" \
            -addext 'basicConstraints=critical,CA:FALSE' -addext 'extendedKeyUsage=serverAuth' \
            -keyout "$key" -out "$cert"
        chgrp sstv-wan "$key" "$cert"
        chmod 0640 "$key" "$cert"
    fi
    tls=(--cacert "$cert")
fi

users=/etc/sstv-wan/users
password=''
if [[ ! -s $users ]]; then
    password=$(openssl rand -hex 16)
    hash=$(printf '%s\n' "$password" | openssl passwd -6 -stdin)
    printf 'sstv-remote:%s\n' "$hash" > "$users"
    chgrp sstv-wan "$users"
    chmod 0640 "$users"
    printf 'New WAN login: sstv-remote / %s\n' "$password"
fi

sed -e "s%@ADDRESS@%$address%g" -e "s%@EDGE@%$edge%g" wan-nginx.conf > /etc/sstv-wan/nginx.conf
: > /etc/sstv-wan/forwarded-http.conf
if [[ $# -eq 4 ]]; then
    lan=$(ip -o -4 addr show | awk -v addr="$address" '{split($4, ip, "/"); if (ip[1] == addr) print $4}' |
        python3 -c 'from ipaddress import ip_interface; print(ip_interface(input()).network)')
    sed -e "s%@ADDRESS@%$address%g" -e "s%@EDGE@%$edge%g" -e "s%@LAN@%$lan%g" \
        wan-forwarded-http.conf > /etc/sstv-wan/forwarded-http.conf
fi
chgrp sstv-wan /etc/sstv-wan/nginx.conf /etc/sstv-wan/forwarded-http.conf
chmod 0640 /etc/sstv-wan/nginx.conf /etc/sstv-wan/forwarded-http.conf
install -m 0644 sstv-wan.service sstv-wan-renew.service sstv-wan-renew.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable sstv-wan.service
systemctl restart sstv-wan.service
if [[ $# -eq 1 ]]; then
    systemctl enable --now sstv-wan-renew.timer
else
    systemctl disable --now sstv-wan-renew.timer
fi

https_suffix=":$https_port"
[[ $https_port != 443 ]] || https_suffix=''
endpoint="https://$edge$https_suffix/api/status"
connect=(--noproxy '*' --connect-to "$edge:$https_port:$address:443")
status=$(curl "${tls[@]}" "${connect[@]}" --retry 5 --retry-connrefused --retry-delay 1 -sS -o /dev/null -w '%{http_code}' "$endpoint")
[[ $status == 401 ]]
if [[ -n $password ]]; then
    printf 'user = "sstv-remote:%s"\n' "$password" | curl --config - "${tls[@]}" "${connect[@]}" -fsS "$endpoint"
    printf '\n'
fi
printf 'Forwarded HTTPS dashboard: https://%s%s/\n' "$edge" "$https_suffix"
if [[ $# -eq 1 ]]; then
    systemctl list-timers sstv-wan-renew.timer --no-pager
else
    http_endpoint="http://$edge:$http_port/api/status"
    http_connect=(--noproxy '*' --connect-to "$edge:$http_port:$address:80")
    [[ $(curl "${http_connect[@]}" -sS -o /dev/null -w '%{http_code}' "$http_endpoint") == 401 ]]
    if [[ -n $password ]]; then
        printf 'user = "sstv-remote:%s"\n' "$password" | curl --config - "${http_connect[@]}" -fsS "$http_endpoint" >/dev/null
    fi
    printf 'Forwarded HTTP dashboard: http://%s:%s/\n' "$edge" "$http_port"
    printf 'HTTPS certificate SHA-256\n'
    openssl x509 -in "$cert" -noout -sha256 -fingerprint | cut -d= -f2 | tr -d ':'
fi
