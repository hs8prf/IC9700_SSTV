#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo 'Run with sudo: sudo bash install.sh' >&2
    exit 1
fi
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

apt-get install -y --no-upgrade --no-install-recommends python3-venv ffmpeg alsa-utils curl iproute2 openssl libopus0 libportaudio2
python3 - <<'PY'
import sys

if sys.version_info < (3, 11):
    raise SystemExit('SSTV requires Python 3.11 or newer.')
PY

if ! id sstv >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin sstv
fi

install -d -o root -g root -m 0755 /opt/sstv /opt/sstv/templates /opt/sstv/static
install -d -o root -g sstv -m 0750 /etc/sstv
if [[ ! -x /opt/sstv/venv/bin/python ]]; then
    python3 -m venv /opt/sstv/venv
fi
/opt/sstv/venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt

install -m 0644 station.py encode.py ic9700.py sstv_rx.py /opt/sstv/
install -m 0644 templates/index.html /opt/sstv/templates/
install -m 0644 static/dashboard.css static/dashboard.js /opt/sstv/static/
if [[ ! -e /etc/sstv/config.toml ]]; then
    install -o root -g sstv -m 0640 config.example.toml /etc/sstv/config.toml
fi
install -m 0644 sstv.service /etc/systemd/system/sstv.service
systemctl daemon-reload
systemctl enable sstv.service
systemctl restart sstv.service

# Check the actual listener. A service can report active before binding its socket.
if ! /opt/sstv/venv/bin/python - <<'PY'
from time import sleep
from urllib.request import urlopen
from json import load

for _ in range(15):
    try:
        with urlopen('http://127.0.0.1:8080/api/status', timeout=1) as endpoint:
            if 'tx_waiting' in load(endpoint):
                break
    except (OSError, ValueError):
        pass
    sleep(1)
else:
    raise SystemExit('The SSTV dashboard did not start on 127.0.0.1:8080')
PY
then
    journalctl -u sstv.service -n 25 --no-pager >&2
    exit 1
fi
