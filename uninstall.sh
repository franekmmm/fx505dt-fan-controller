#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
chmod +x "$SCRIPT_DIR/install.sh" "$SCRIPT_DIR/uninstall.sh"
if [[ $EUID -ne 0 ]]; then
  echo "Please run the uninstaller with: sudo ./uninstall.sh" >&2
  exit 1
fi
systemctl disable --now fx505dt-fanctl.service 2>/dev/null || true
if [[ -x /usr/local/sbin/fx505dt-fanctl.py ]]; then
  if ! /usr/bin/python3 /usr/local/sbin/fx505dt-fanctl.py --auto; then
    echo "Could not confirm ASUS automatic cooling. Installed recovery files were kept." >&2
    echo "Check that no foreground controller is running, then retry: sudo fx505dt-fanctl --auto" >&2
    exit 1
  fi
fi
rm -f /etc/systemd/system/fx505dt-fanctl.service
rm -f /usr/local/sbin/fx505dt-fanctl.py /usr/local/bin/fx505dt-fanctl
rm -f /usr/share/fx505dt-fanctl/dashboard.html
rmdir /usr/share/fx505dt-fanctl 2>/dev/null || true
rm -f /usr/lib/systemd/system-sleep/95-fx505dt-fanctl
rm -f /etc/modules-load.d/fx505dt-fanctl.conf
rm -f /usr/share/doc/fx505dt-fanctl/README.md /usr/share/doc/fx505dt-fanctl/CHANGELOG.md
rmdir /usr/share/doc/fx505dt-fanctl 2>/dev/null || true
systemctl daemon-reload
systemctl reset-failed fx505dt-fanctl.service 2>/dev/null || true
echo "Controller removed after ASUS automatic cooling was restored."
echo "Configuration preserved: /etc/fx505dt-fanctl/"
echo "Telemetry preserved: /var/log/fx505dt-fanctl/"
