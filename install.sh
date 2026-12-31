#!/bin/bash
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
chmod +x "$SCRIPT_DIR/install.sh" "$SCRIPT_DIR/uninstall.sh" "$SCRIPT_DIR/fx505dt-fanctl.py" "$SCRIPT_DIR/95-fx505dt-fanctl-sleep" "$SCRIPT_DIR/verify-package.sh"

# Terminal styling is automatic and respects NO_COLOR / redirected output.
if [[ -t 1 && -z "${NO_COLOR:-}" && "${TERM:-}" != "dumb" ]]; then
  C_RESET=$'\033[0m'; C_BOLD=$'\033[1m'; C_DIM=$'\033[2m'
  C_CYAN=$'\033[1;36m'; C_GREEN=$'\033[1;32m'; C_YELLOW=$'\033[1;33m'; C_RED=$'\033[1;31m'
else
  C_RESET=''; C_BOLD=''; C_DIM=''; C_CYAN=''; C_GREEN=''; C_YELLOW=''; C_RED=''
fi
section() { printf '\n%b◆ %s%b\n' "$C_CYAN" "$1" "$C_RESET"; }
ok() { printf '  %b✓%b %s\n' "$C_GREEN" "$C_RESET" "$1"; }
warn() { printf '  %b!%b %s\n' "$C_YELLOW" "$C_RESET" "$1"; }
info() { printf '  %b·%b %s\n' "$C_DIM" "$C_RESET" "$1"; }
fail() { printf '%b✗ %s%b\n' "$C_RED" "$1" "$C_RESET" >&2; }

printf '%b╭──────────────────────────────────────────────────────────╮%b\n' "$C_CYAN" "$C_RESET"
printf '%b│%b  %bFX505DT FAN CONTROLLER · INSTALLER%b                        %b│%b\n' "$C_CYAN" "$C_RESET" "$C_BOLD" "$C_RESET" "$C_CYAN" "$C_RESET"
printf '%b╰──────────────────────────────────────────────────────────╯%b\n' "$C_CYAN" "$C_RESET"

section "Before we begin"
if [[ $EUID -ne 0 ]]; then
  fail "Please run this installer with: sudo ./install.sh"
  exit 1
fi

if [[ ! -x /usr/bin/python3 ]]; then
  fail "Missing required dependency: /usr/bin/python3. Install Debian's python3 package before continuing."
  exit 1
fi
if ! /usr/bin/python3 - <<'PYCHECK'
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PYCHECK
then
  fail "Python 3.10 or newer is required; Debian 13 normally provides Python 3.13."
  exit 1
fi
ok "Python 3.10+ is available"

section "Checking supported laptop and operating system"
if [[ ! -r /etc/os-release ]]; then
  fail "Cannot identify the operating system; refusing installation."
  exit 1
fi
# shellcheck disable=SC1091
. /etc/os-release
if [[ "${ID:-}" != "debian" || "${VERSION_ID:-}" != "13" ]]; then
  fail "This release is tested only on Debian 13 (Trixie). Detected: ${PRETTY_NAME:-unknown}."
  info "No live fan-control files were installed. Other distributions are not supported yet."
  exit 1
fi

PRODUCT="$(cat /sys/class/dmi/id/product_name 2>/dev/null || true)"
if [[ "${PRODUCT^^}" != *FX505DT* ]]; then
  fail "This package is only for ASUS TUF Gaming FX505DT; detected: ${PRODUCT:-unknown}."
  exit 1
fi
BIOS="$(cat /sys/class/dmi/id/bios_version 2>/dev/null || true)"
if [[ "$BIOS" != "FX505DT.316" ]]; then
  fail "This release is validated only for BIOS FX505DT.316; detected: ${BIOS:-unknown}."
  info "Refusing installation because its embedded-controller writes are BIOS-specific."
  exit 1
fi
ok "ASUS TUF Gaming FX505DT detected"
ok "BIOS FX505DT.316 detected"

section "Checking required dependencies"
# Dependency preflight: finish every required check before installing/replacing files.
# These are the external utilities used by this installer itself, in addition
# to the runtime sensor/module tools checked below. Fail before changing the
# installed controller if a minimal/custom Debian image lacks one.
for required_command in systemctl modprobe install ln cp chmod dirname cat date sed tail tr; do
  if ! command -v "$required_command" >/dev/null 2>&1; then
    fail "Missing required command: $required_command. Install the matching Debian base package before continuing."
    exit 1
  fi
done
ok "Required system commands are available"

if ! modprobe acpi_call 2>/dev/null; then
  fail "Missing required kernel module: acpi_call. Install acpi-call-dkms and matching kernel headers, then check Secure Boot/module signing."
  exit 1
fi
if [[ ! -f /proc/acpi/call ]]; then
  fail "acpi_call was requested but /proc/acpi/call is unavailable. No files were installed."
  exit 1
fi
ok "acpi_call module and /proc/acpi/call are ready"

section "Checking temperature sensors"
# These drivers provide the required AMD CPU temperature source and the ASUS
# platform-policy interface used to reload the firmware fan table.
modprobe k10temp 2>/dev/null || true
modprobe asus_nb_wmi 2>/dev/null || true
if [[ ! -e /sys/devices/platform/asus-nb-wmi/throttle_thermal_policy ]]; then
  warn "asus_nb_wmi throttle_thermal_policy is unavailable; the ACPI fan-table fallback will be used."
else
  ok "ASUS platform-policy interface is available"
fi

if ! /usr/bin/python3 - <<'PYDEPS'
from pathlib import Path
import math
found = False
for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
    try:
        if (hwmon / "name").read_text().strip() != "k10temp":
            continue
        for temp_file in hwmon.glob("temp*_input"):
            try:
                celsius = int(temp_file.read_text().strip()) / 1000.0
            except (OSError, ValueError):
                continue
            if math.isfinite(celsius) and 0.0 < celsius <= 115.0:
                found = True
                break
    except OSError:
        continue
if not found:
    raise SystemExit(1)
PYDEPS
then
  fail "Missing required CPU temperature telemetry: no valid k10temp hwmon reading was found."
  info "Check that the AMD k10temp driver is available and that the laptop exposes its CPU temperature."
  exit 1
fi
ok "AMD k10temp CPU temperature is readable"

if ! command -v nvidia-smi >/dev/null 2>&1; then
  fail "Missing required NVIDIA utility: nvidia-smi. Install the Debian NVIDIA driver package and confirm the GTX 1650 driver is loaded."
  exit 1
fi
NVIDIA_TEMP="$(nvidia-smi --query-gpu=temperature.gpu --format=csv,noheader,nounits 2>/dev/null | sed -n '1p' | tr -d '[:space:]' || true)"
if [[ ! "$NVIDIA_TEMP" =~ ^[0-9]+$ ]] || (( NVIDIA_TEMP < 1 || NVIDIA_TEMP > 115 )); then
  fail "nvidia-smi is present but did not return a usable GTX 1650 temperature (got: ${NVIDIA_TEMP:-empty})."
  info "Check the NVIDIA driver/GPU state before installing; live control requires this temperature sensor."
  exit 1
fi

ok "NVIDIA nvidia-smi temperature is readable (${NVIDIA_TEMP}°C)"
info "Optional: sensors/lm-sensors, AMD edge temperature and NVMe temperature are not required."

section "Preparing installation"
if systemctl is-active --quiet fx505dt-fanctl.service; then
  fail "The fan-controller service is running. Stop it before upgrading: sudo systemctl stop fx505dt-fanctl.service"
  exit 1
fi
# Refuse to replace an executable while a foreground controller owns its lock.
if ! /usr/bin/python3 - <<'PYLOCK'
import fcntl, os, sys
path = "/run/lock/fx505dt-fanctl.lock"
os.makedirs(os.path.dirname(path), exist_ok=True)
fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
try:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(1)
finally:
    os.close(fd)
PYLOCK
then
  fail "A foreground controller is running. Stop it with Ctrl+C before upgrading."
  exit 1
fi

if systemctl is-enabled --quiet fx505dt-fanctl.service 2>/dev/null; then
  warn "Disabling the existing controller service during upgrade; it will remain stopped until you enable it."
  systemctl disable fx505dt-fanctl.service
fi

backup_if_present() {
  local target="$1"
  if [[ -e "$target" ]]; then
    cp -a "$target" "$target.backup-$(date +%Y%m%d-%H%M%S)"
  fi
}
backup_if_present /usr/local/sbin/fx505dt-fanctl.py
backup_if_present /usr/local/bin/fx505dt-fanctl
backup_if_present /etc/systemd/system/fx505dt-fanctl.service
backup_if_present /usr/share/fx505dt-fanctl/dashboard.html
backup_if_present /usr/lib/systemd/system-sleep/95-fx505dt-fanctl
backup_if_present /usr/share/doc/fx505dt-fanctl/README.md
backup_if_present /usr/share/doc/fx505dt-fanctl/CHANGELOG.md
backup_if_present /etc/modules-load.d/fx505dt-fanctl.conf

install -D -m 0755 "$SCRIPT_DIR/fx505dt-fanctl.py" /usr/local/sbin/fx505dt-fanctl.py
install -D -m 0644 "$SCRIPT_DIR/fx505dt-fanctl.service" /etc/systemd/system/fx505dt-fanctl.service
install -D -m 0644 "$SCRIPT_DIR/dashboard.html" /usr/share/fx505dt-fanctl/dashboard.html
install -D -m 0755 "$SCRIPT_DIR/95-fx505dt-fanctl-sleep" /usr/lib/systemd/system-sleep/95-fx505dt-fanctl
install -D -m 0644 "$SCRIPT_DIR/README.md" /usr/share/doc/fx505dt-fanctl/README.md
install -D -m 0644 "$SCRIPT_DIR/CHANGELOG.md" /usr/share/doc/fx505dt-fanctl/CHANGELOG.md
install -d -m 0755 /etc/fx505dt-fanctl
if [[ ! -e /etc/fx505dt-fanctl/config.json ]]; then
  install -m 0644 "$SCRIPT_DIR/config.json" /etc/fx505dt-fanctl/config.json
  # Older profile labels are migrated to the generic profile names.
  if [[ -r /etc/default/fx505dt-fanctl ]]; then
    OLD_PROFILE="$(sed -n 's/^FX505DT_PROFILE=//p' /etc/default/fx505dt-fanctl | tail -n1 | tr -d '"\047')"
    case "$OLD_PROFILE" in
      silent|balanced|performance) NEW_PROFILE="$OLD_PROFILE" ;;
      audio|streaming|"") NEW_PROFILE=balanced ;;
      *) NEW_PROFILE=balanced ;;
    esac
    /usr/bin/python3 - "$NEW_PROFILE" /etc/fx505dt-fanctl/config.json <<'PYCFG'
import json, sys
profile, path = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    config = json.load(handle)
config["profile"] = profile
with open(path, "w", encoding="utf-8") as handle:
    json.dump(config, handle, indent=2)
    handle.write("\n")
PYCFG
    ok "Migrated the saved profile to '$NEW_PROFILE'"
  else
    ok "Installed the default Balanced profile"
  fi
else
  ok "Preserved existing /etc/fx505dt-fanctl/config.json"
fi

ln -sfn /usr/local/sbin/fx505dt-fanctl.py /usr/local/bin/fx505dt-fanctl
install -d -m 0755 /var/log/fx505dt-fanctl /run/lock
printf 'acpi_call\n' > /etc/modules-load.d/fx505dt-fanctl.conf
systemctl daemon-reload
chmod 0755 "$SCRIPT_DIR/install.sh" "$SCRIPT_DIR/uninstall.sh"

section "Installation complete"
printf '  %b✓%b Installed FX505DT Fan Controller v1.1.0\n' "$C_GREEN" "$C_RESET"
info "The controller was NOT started or enabled. Your laptop is not being controlled yet."
info "Default profile: Balanced"
warn "RPM is best-effort firmware telemetry: 0 or N/A may appear while a fan spins."
section "Next steps"
printf '  %b1.%b Read-only checks\n' "$C_BOLD" "$C_RESET"
printf '     sudo fx505dt-fanctl --doctor\n     sudo fx505dt-fanctl --status\n     sudo fx505dt-fanctl --dry-run --samples 12\n'
printf '  %b2.%b Supervised test (after the checks pass)\n' "$C_BOLD" "$C_RESET"
printf '     sudo fx505dt-fanctl\n'
info "Logging: friendly by default; use -v 1 for standard detail or -v 2 for debug."
info "Dashboard while running: http://127.0.0.1:8765/"
info "Ctrl+C performs a fast firmware restore; the BIOS may reassert later."
warn "Do not enable automatic startup until both physical fans pass supervised load testing."
info "Supported: ASUS TUF Gaming FX505DT · BIOS FX505DT.316 · Debian 13 (Trixie)."
printf '\n%bReady for your first supervised test.%b\n' "$C_GREEN" "$C_RESET"
