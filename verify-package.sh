#!/bin/bash
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "$0")" && pwd)"
cd "$ROOT"

python3 -m py_compile fx505dt-fanctl.py
python3 -m unittest discover -s tests -v
bash -n install.sh uninstall.sh 95-fx505dt-fanctl-sleep verify-package.sh
python3 -m json.tool config.json >/dev/null
python3 fx505dt-fanctl.py --help >/dev/null
python3 fx505dt-fanctl.py --version | grep -q '1.1.0'

python3 - <<'PY'
import ast
import json
from pathlib import Path
source = Path("fx505dt-fanctl.py").read_text(encoding="utf-8")
ast.parse(source)
for required in ("VERSION = \"1.1.0\"", "FX505DT.316", "throttle_thermal_policy", "WR_M",
                "SF_A", "EC_POST_RESET_VERIFY_SECONDS = 30.0", "describe_fan_rpm_telemetry",
                "settle_window=False", "Please wait", "30-second observation window", "def print_doctor()",
                "LOG_VERBOSITY = 0", "FriendlyVerbosityFilter", "is_expected_ec_flag_state_error",
                "def build_argument_parser()", "0 = friendly", "1 = standard", "2 = debug", "--verbose"):

    if required not in source:
        raise SystemExit(f"missing expected release/model-specific item: {required}")
config = json.loads(Path("config.json").read_text(encoding="utf-8"))
if config.get("profile") != "balanced":
    raise SystemExit("factory configuration must select Balanced")
# Keep the dashboard fallback embedded in the Python source exactly in sync
# with the dashboard that install.sh places under /usr/share.
tree = ast.parse(source)
embedded = None
for node in tree.body:
    if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "DASHBOARD_HTML" for target in node.targets
    ):
        embedded = ast.literal_eval(node.value)
        break
if embedded is None or embedded != Path("dashboard.html").read_text(encoding="utf-8"):
    raise SystemExit("embedded dashboard and dashboard.html are out of sync")
page = Path("dashboard.html").read_text(encoding="utf-8")
for required in ('id="cpuGraph"', 'id="gpuGraph"', 'id="profileSelect"',
                 "setPointerCapture", "live-line", "setInterval(refresh,2500)",
                 "Default · ", "0 RPM", "not a reliable fan-health test",
                 "Save changes to profile", "Update custom profile"):
    if required not in page:
        raise SystemExit(f"dashboard missing required UI feature: {required}")
for removed in ('id="cpuPoints"', 'id="gpuPoints"', 'function formatPoints'):
    if removed in page:
        raise SystemExit(f"dashboard still contains redundant curve-point text: {removed}")
if "terminal_color_enabled(sys.stdout)" not in source or "\\033[1;32m" not in source:
    raise SystemExit("--doctor terminal colour support is missing")
installer = Path("install.sh").read_text(encoding="utf-8")
for required in ("modprobe acpi_call", "k10temp", "nvidia-smi", "Checking required dependencies",
                 "NO_COLOR", "Installation complete", "v1.1.0", "-v 1", "-v 2"):
    if required not in installer:
        raise SystemExit(f"installer missing dependency preflight check: {required}")
readme = Path("README.md").read_text(encoding="utf-8")
for heading in ("## Part 1 — The super-beginner guide", "## Part 2 — Everyday use and the dashboard",
                 "## Part 3 — Expert and developer reference"):
    if heading not in readme:
        raise SystemExit(f"README missing required section: {heading}")
for required in ("`-v 0`", "`-v 1`", "`-v 2`", "`--verbose`", "`--auto-if-owned`"):
    if required not in readme:
        raise SystemExit(f"README missing CLI documentation: {required}")
changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")
if "# FX505DT Fan Controller 1.1.0" not in changelog:
    raise SystemExit("CHANGELOG version is incorrect")
PY

for f in install.sh uninstall.sh fx505dt-fanctl.py 95-fx505dt-fanctl-sleep verify-package.sh; do
  test -x "$f" || { echo "Missing executable permission: $f" >&2; exit 1; }
done

if grep -RniE 'v0\.[0-8]|v0\.9\.[0-6]|prime-run|NVIDIA PRIME helper|README\.txt|in v0\.' \
  README.md CHANGELOG.md fx505dt-fanctl.py dashboard.html install.sh uninstall.sh fx505dt-fanctl.service 95-fx505dt-fanctl-sleep tests 2>/dev/null; then
  echo "Unexpected old-release or removed GPU-test-tool reference found." >&2
  exit 1
fi

if command -v node >/dev/null 2>&1; then
  TMP_JS="$(mktemp --suffix=.js)"
  trap 'rm -f "$TMP_JS"' EXIT
  python3 - "$TMP_JS" <<'PYJS'
import re, sys
from pathlib import Path
page = Path("dashboard.html").read_text(encoding="utf-8")
scripts = re.findall(r"<script>(.*?)</script>", page, flags=re.S)
if not scripts:
    raise SystemExit("dashboard JavaScript block not found")
Path(sys.argv[1]).write_text("\\n".join(scripts), encoding="utf-8")
PYJS
  node --check "$TMP_JS"
  rm -f "$TMP_JS"
  trap - EXIT
else
  echo "Node.js not found; dashboard JavaScript syntax check skipped (optional developer check)."
fi

if command -v systemd-analyze >/dev/null 2>&1; then
  systemd-analyze verify fx505dt-fanctl.service
fi

printf '\nAll software-only release checks passed. Physical fan response still requires supervised hardware testing.\n'
