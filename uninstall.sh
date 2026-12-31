#!/bin/bash
# Entfernt ally-touchpad wieder. /etc/ally-touchpad.conf bleibt erhalten.
set -euo pipefail
sudo systemctl disable --now ally-touchpad.service 2>/dev/null || true
sudo rm -f /etc/systemd/system/ally-touchpad.service
sudo rm -rf /usr/local/lib/ally-touchpad
sudo systemctl daemon-reload
echo "Entfernt. Die Einstellungen in /etc/ally-touchpad.conf kannst du von Hand löschen."
