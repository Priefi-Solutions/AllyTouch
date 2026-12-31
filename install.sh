#!/bin/bash
# Installiert ally-touchpad als systemd-Dienst. Erneut ausführen = aktualisieren.
set -euo pipefail
cd "$(dirname "$0")"

if ! python3 -c "import evdev" 2>/dev/null; then
    echo "python-evdev fehlt, wird installiert ..."
    sudo pacman -S --needed python-evdev
fi

sudo install -Dm644 ally_touchpad.py /usr/local/lib/ally-touchpad/ally_touchpad.py
sudo install -Dm644 ally_overlay.py  /usr/local/lib/ally-touchpad/ally_overlay.py
sudo install -Dm644 README.md        /usr/local/lib/ally-touchpad/README.md
sudo install -Dm644 ally-touchpad.service /etc/systemd/system/ally-touchpad.service
if [ ! -e /etc/ally-touchpad.conf ]; then
    sudo install -Dm644 ally-touchpad.conf /etc/ally-touchpad.conf
else
    echo "/etc/ally-touchpad.conf existiert schon und bleibt unverändert."
fi

sudo systemctl daemon-reload
sudo systemctl enable ally-touchpad.service
sudo systemctl restart ally-touchpad.service
echo
systemctl --no-pager status ally-touchpad.service | head -15
echo
echo "Fertig. Log ansehen: journalctl -u ally-touchpad -f"
