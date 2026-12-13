#!/usr/bin/env bash
set -euo pipefail

client=/opt/sstv-acme/bin/certbot
name=sstv-wan
if [[ $# -eq 1 ]]; then
    address=$1
    if [[ ! -x $client ]]; then
        python3 -m venv /opt/sstv-acme
        PIP_CONFIG_FILE=/dev/null /opt/sstv-acme/bin/python -m pip install --disable-pip-version-check \
            --index-url https://pypi.org/simple 'certbot>=5.4,<6'
    fi
    "$client" certonly --standalone --http-01-address "$address" \
        --preferred-challenges http --preferred-profile shortlived --ip-address "$address" \
        --cert-name "$name" --non-interactive --agree-tos --register-unsafely-without-email --keep-until-expiring
else
    "$client" renew --cert-name "$name" --non-interactive
fi

live=/etc/letsencrypt/live/$name
target=/etc/sstv-wan
if [[ -d $target ]]; then
    if ! cmp -s "$live/fullchain.pem" "$target/fullchain.pem" ||
            ! cmp -s "$live/privkey.pem" "$target/privkey.pem"; then
        install -o root -g sstv-wan -m 0640 "$live/fullchain.pem" "$target/fullchain.pem"
        install -o root -g sstv-wan -m 0640 "$live/privkey.pem" "$target/privkey.pem"
        if systemctl is-active --quiet sstv-wan; then
            systemctl reload sstv-wan
        fi
    fi
fi
