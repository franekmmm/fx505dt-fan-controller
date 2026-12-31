#!/usr/bin/env python3
"""FX505DT Fan Controller v1.1.0.

This controller is restricted to the ASUS TUF Gaming FX505DT with BIOS
FX505DT.316 on Debian 13. It uses reverse-engineered ACPI EC methods and is
not an ASUS-supported or hardware-certified cooling controller. Physical fan
response must be validated before enabling unattended operation.
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import glob
import http.server
import json
import logging
import math
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

VERSION = "1.1.0"
MODEL_TOKEN = "FX505DT"
TESTED_BIOS_VERSION = "FX505DT.316"
ACPI_CALL = Path("/proc/acpi/call")
THERMAL_POLICY_FILE = Path("/sys/devices/platform/asus-nb-wmi/throttle_thermal_policy")
ACPI_LOCK = Path("/run/lock/fx505dt-acpi-call.lock")
INSTANCE_LOCK = Path("/run/lock/fx505dt-fanctl.lock")
OWNERSHIP_MARKER = Path("/run/lock/fx505dt-fanctl.owned")
CONFIG_FILE = Path("/etc/fx505dt-fanctl/config.json")
STATUS_DIR = Path("/run/fx505dt-fanctl")
STATUS_FILE = STATUS_DIR / "status.json"
HISTORY_DIR = Path("/var/log/fx505dt-fanctl")
HISTORY_FILE = HISTORY_DIR / "history.csv"
DASHBOARD_FILE = Path("/usr/share/fx505dt-fanctl/dashboard.html")
OS_RELEASE_FILE = Path("/etc/os-release")
POLL_SECONDS = 2.0
LOG_INTERVAL_SECONDS = 20.0
FRIENDLY_STATUS_INTERVAL_SECONDS = 30.0
FRIENDLY_EMERGENCY_INTERVAL_SECONDS = 10.0
# The BIOS can reassert the EC full-on bits during an ordinary session. Check
# frequently enough to notice this promptly, but serialize every ACPI request.
EC_CHECK_SECONDS = 3.0
# A stuck EC state is already the BIOS's full-on safety state. Recovery is
# retried periodically rather than hammering ACPI in a tight loop.
EC_FAULT_RETRY_SECONDS = 10.0
EC_RETRY_SECONDS = 5.0
EC_RESET_MAX_ATTEMPTS = 2
EC_RESET_BACKOFF_SECONDS = (1.5,)
EC_TABLE_SETTLE_SECONDS = 0.8
EC_WRITE_SETTLE_SECONDS = 0.4
EC_VERIFY_SAMPLES = 4
EC_VERIFY_INTERVAL_SECONDS = 0.4
# Owner logs showed the BIOS could reassert 0x40 about 17 seconds after a
# successful short readback. Do not start low-PWM control until the registers
# have stayed clear through a longer settling window.
EC_POST_RESET_VERIFY_SECONDS = 30.0
EC_POST_RESET_VERIFY_INTERVAL_SECONDS = 1.0
EC_CLEAR_CONFIRM_SAMPLES = 3
EC_CLEAR_CONFIRM_INTERVAL_SECONDS = 0.3
MIN_PWM = 50  # approximately 19.6%; values below this are intentionally prohibited
MAX_PWM = 255
CROSS_COUPLING_C = 8.0
NVME_COUPLING_OFFSET_C = 15.0
CPU_EMERGENCY_C = 82.0
GPU_EMERGENCY_C = 80.0
NVME_EMERGENCY_C = 75.0
RELEASE_CPU_C = 72.0
RELEASE_GPU_C = 68.0
RELEASE_NVME_C = 65.0
RELEASE_DWELL_SECONDS = 12.0
EMERGENCY_RECOVERY_FALL_PER_TICK = 32
STATUS_WRITE_SECONDS = 2.0
HISTORY_MAX_BYTES = 8 * 1024 * 1024
HISTORY_BACKUPS = 2
DEFAULT_DASHBOARD_PORT = 8765
RESUME_OFFSET_THRESHOLD_SECONDS = 3.0
COMPETING_FAN_TOOL_NAMES = {"coolercontrold", "fancontrol", "nbfc_service", "nbfc", "thinkfan", "i8kmon", "asusd"}

# Built-in curves are conservative defaults for the supported FX505DT platform.
DEFAULT_CONFIG: dict[str, Any] = {
    "profile": "balanced",
    "custom_profiles": {},
    "dashboard": True,
    "dashboard_port": DEFAULT_DASHBOARD_PORT,
    "poll_seconds": POLL_SECONDS,
    "curves": {
        "silent": {
            "cpu": [[40, 50], [66, 50], [69, 55], [72, 75], [75, 115], [78, 170], [80, 225], [82, 255]],
            "gpu": [[40, 50], [66, 50], [69, 58], [72, 85], [75, 130], [78, 185], [80, 235], [82, 255]],
        },
        "balanced": {
            "cpu": [[40, 50], [63, 50], [66, 55], [69, 80], [72, 120], [75, 165], [78, 205], [80, 235], [82, 255]],
            "gpu": [[40, 50], [63, 50], [66, 58], [69, 88], [72, 130], [75, 180], [78, 220], [80, 245], [82, 255]],
        },
        "performance": {
            "cpu": [[40, 50], [58, 50], [62, 60], [66, 78], [70, 112], [74, 160], [78, 215], [80, 240], [82, 255]],
            "gpu": [[40, 50], [58, 50], [62, 64], [66, 86], [70, 125], [74, 175], [78, 225], [80, 245], [82, 255]],
        },
    },
}
PROFILES = {
    "silent": {"label": "Silent", "description": "Lowest noise; slower response, same emergency protection.",
               "rise_alpha": 0.13, "fast_rise_alpha": 0.32, "fast_rise_at": 76.0,
               "fall_alpha": 0.18, "fall_step": 6, "rise_steps": (1, 3, 7, 14)},
    "balanced": {"label": "Balanced", "description": "Recommended everyday cooling with a quiet low-temperature range.",
                 "rise_alpha": 0.20, "fast_rise_alpha": 0.42, "fast_rise_at": 75.0,
                 "fall_alpha": 0.20, "fall_step": 5, "rise_steps": (3, 6, 12, 20)},
    "performance": {"label": "Performance", "description": "Earlier and faster cooling for sustained demanding work.",
                    "rise_alpha": 0.32, "fast_rise_alpha": 0.58, "fast_rise_at": 72.0,
                    "fall_alpha": 0.25, "fall_step": 5, "rise_steps": (4, 8, 16, 24)},
}
EC_REPAIR_WRITES = (
    ("0x0520", "0x92"), ("0x0521", "0xbc"), ("0x0522", "0xbd"),
    ("0x0523", "0x9f"), ("0x0524", "0x9f"), ("0x052b", "0x9e"),
    ("0x052d", "0x01"),
)
HISTORY_FIELDS = [
    "timestamp", "profile", "mode", "cpu_c", "amd_edge_c", "nvidia_c", "nvme_c",
    "cpu_control_c", "gpu_control_c", "cpu_pwm", "gpu_pwm", "cpu_rpm", "gpu_rpm",
    "cpu_load_percent", "nvidia_util_percent", "nvidia_power_w", "alert",
]

LOG = logging.getLogger("fx505dt-fanctl")
CONFIG_LOCK = threading.RLock()
_running = True
_resume_requested = False
# 0 = friendly/concise (default), 1 = previous INFO-level output, 2 = DEBUG.
LOG_VERBOSITY = 0


class TerminalLogFormatter(logging.Formatter):
    """Readable severity-coloured logs when attached to an interactive terminal."""

    LEVEL_COLORS = {
        logging.DEBUG: "\033[2;37m",
        logging.INFO: "\033[36m",
        logging.WARNING: "\033[1;33m",
        logging.ERROR: "\033[1;31m",
        logging.CRITICAL: "\033[1;37;41m",
    }

    def __init__(self, stream: Any) -> None:
        super().__init__()
        self.use_color = (getattr(stream, "isatty", lambda: False)() and
                          "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb")

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, "%H:%M:%S")
        level = f"{record.levelname:<8}"
        if self.use_color:
            color = self.LEVEL_COLORS.get(record.levelno, "")
            level = f"{color}{level}\033[0m"
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)
        return f"{timestamp} {level} fx505dt-fanctl: {message}"


class FriendlyVerbosityFilter(logging.Filter):
    """Hide expected EC-recovery implementation details in default mode only.

    Actionable sensor, temperature, platform, process and fan-write faults are
    deliberately not filtered. Verbosity 1 and 2 retain the full diagnostics.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not (LOG_VERBOSITY == 0 and getattr(record, "ec_recovery_detail", False))


def configure_console_logging(verbosity: int = 0) -> None:
    global LOG_VERBOSITY
    if verbosity not in (0, 1, 2):
        raise ValueError("verbosity must be 0, 1 or 2")
    LOG_VERBOSITY = verbosity
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    handler = logging.StreamHandler()
    handler.setLevel(logging.DEBUG if verbosity >= 2 else logging.INFO)
    handler.addFilter(FriendlyVerbosityFilter())
    handler.setFormatter(TerminalLogFormatter(handler.stream))
    root.handlers.clear()
    root.addHandler(handler)


def set_console_verbosity(verbosity: int) -> None:
    """Apply one of the public three verbosity levels to console/journal logs."""
    global LOG_VERBOSITY
    if verbosity not in (0, 1, 2):
        raise ValueError("verbosity must be 0, 1 or 2")
    LOG_VERBOSITY = verbosity
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    for handler in root.handlers:
        handler.setLevel(logging.DEBUG if verbosity >= 2 else logging.INFO)


def log_ec_recovery_detail(level: int, message: str, *args: Any) -> None:
    """Log low-level EC retries visibly at -v 1/-v 2, quietly by default."""
    LOG.log(level, message, *args, extra={"ec_recovery_detail": True})


def is_expected_ec_flag_state_error(error: BaseException | str) -> bool:
    """Identify the specific recoverable bit-6-not-clear result, not I/O faults."""
    return str(error).startswith("EC full-on flags did not remain clear")


def terminal_color_enabled(stream: Any = None) -> bool:
    target = stream if stream is not None else sys.stdout
    return (getattr(target, "isatty", lambda: False)() and
            "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb")


def print_startup_banner(profile_hint: Optional[str], dry_run: bool) -> None:
    """Show a compact launch summary only in an interactive terminal."""
    if not sys.stdout.isatty():
        return
    color = terminal_color_enabled()
    cyan = "\033[1;36m" if color else ""
    green = "\033[1;32m" if color else ""
    dim = "\033[2m" if color else ""
    reset = "\033[0m" if color else ""
    mode = "DRY RUN — NO FAN WRITES" if dry_run else "LIVE CONTROL — SUPERVISED SESSION"

    def line(text: str, accent: str = "") -> None:
        # 60-column frame: one left space + 58 visible content columns + one right space.
        content = text[:58].ljust(58)
        print(f"{cyan}│{reset} {accent}{content}{reset} {cyan}│{reset}")

    print(f"\n{cyan}╭────────────────────────────────────────────────────────────╮{reset}")
    line("FX505DT FAN CONTROLLER")
    line(f"Version {VERSION}")
    line(mode, green)
    print(f"{cyan}├────────────────────────────────────────────────────────────┤{reset}")
    line("Profile: " + (profile_hint or "saved profile (loaded after safety checks)"))
    log_mode = "friendly (default)" if LOG_VERBOSITY == 0 else "standard (-v 1)" if LOG_VERBOSITY == 1 else "debug (-v 2)"
    line("Logs: " + log_mode)
    line("Dashboard: not started during dry run" if dry_run else
         f"Dashboard: http://127.0.0.1:{DEFAULT_DASHBOARD_PORT}/")
    print(f"{cyan}╰────────────────────────────────────────────────────────────╯{reset}")
    print(f"{dim}RPM is firmware telemetry, not a fan-health test. Watch temperatures and airflow.{reset}\n")


configure_console_logging()


@dataclass
class Temps:
    cpu: float
    gpu: float
    nvme: Optional[float]
    apu_edge: Optional[float]
    nvidia_util: Optional[float] = None
    nvidia_power: Optional[float] = None
    cpu_load: Optional[float] = None


@dataclass
class RuntimeSnapshot:
    data: dict[str, Any]
    lock: threading.Lock


class TemperatureFilter:
    def __init__(self) -> None:
        self.value: Optional[float] = None

    def update(self, raw: float, rise_alpha: float, fast_rise_alpha: float,
               fast_rise_at: float, fall_alpha: float) -> float:
        if self.value is None:
            self.value = raw
        elif raw > self.value:
            alpha = fast_rise_alpha if raw >= fast_rise_at else rise_alpha
            self.value += alpha * (raw - self.value)
        else:
            self.value += fall_alpha * (raw - self.value)
        return self.value


class EmergencyLatch:
    """Raw sensor trip, hysteretic release and short dwell before rundown."""
    def __init__(self) -> None:
        self.active = False
        self.recovering = False
        self.below_since: Optional[float] = None

    def update(self, cpu: float, gpu: float, nvme: Optional[float], now: float) -> tuple[bool, bool, str]:
        trip = (cpu >= CPU_EMERGENCY_C or gpu >= GPU_EMERGENCY_C or
                (nvme is not None and nvme >= NVME_EMERGENCY_C))
        if trip:
            newly_active = not self.active
            self.active = True
            self.recovering = False
            self.below_since = None
            return self.active, self.recovering, ("emergency threshold reached" if newly_active else "")
        if self.active:
            cooled = (cpu <= RELEASE_CPU_C and gpu <= RELEASE_GPU_C and
                      (nvme is None or nvme <= RELEASE_NVME_C))
            if cooled:
                if self.below_since is None:
                    self.below_since = now
                elif now - self.below_since >= RELEASE_DWELL_SECONDS:
                    self.active = False
                    self.recovering = True
                    self.below_since = None
                    return self.active, self.recovering, "temperatures cooled; adaptive recovery started"
            else:
                self.below_since = None
        return self.active, self.recovering, ""


def normalise_acpi_output(raw: str, expression: str = "<unknown>") -> str:
    result = raw.strip().strip("\x00").strip()
    if not result:
        raise RuntimeError(f"ACPI returned an empty result for {expression!r}")
    if result.lower().startswith(("error:", "ae_", "not called")):
        raise RuntimeError(f"ACPI evaluation failed for {expression!r}: {result!r}")
    return result


def validate_curve(curve: Any, label: str) -> list[tuple[float, int]]:
    if not isinstance(curve, list) or len(curve) < 2:
        raise ValueError(f"{label} curve must contain at least two points")
    parsed: list[tuple[float, int]] = []
    last_temp = -math.inf
    last_pwm = MIN_PWM
    for point in curve:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            raise ValueError(f"{label} curve point must be [temperature, PWM]")
        if isinstance(point[0], bool) or isinstance(point[1], bool):
            raise ValueError(f"{label} curve points must use numeric values, not booleans")
        try:
            temp = float(point[0])
            pwm_value = float(point[1])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{label} curve contains a non-numeric point") from exc
        if not math.isfinite(temp) or not (-10.0 <= temp <= 120.0):
            raise ValueError(f"{label} curve has invalid temperature {temp}")
        if temp <= last_temp:
            raise ValueError(f"{label} curve temperatures must strictly increase")
        if not math.isfinite(pwm_value) or not pwm_value.is_integer():
            raise ValueError(f"{label} curve PWM must be a whole number")
        pwm = int(pwm_value)
        if not (MIN_PWM <= pwm <= MAX_PWM):
            raise ValueError(f"{label} curve PWM must be in {MIN_PWM}..{MAX_PWM}")
        if pwm < last_pwm:
            raise ValueError(f"{label} curve PWM must be non-decreasing")
        parsed.append((temp, pwm))
        last_temp, last_pwm = temp, pwm
    if parsed[-1][0] > CPU_EMERGENCY_C or parsed[-1][1] != MAX_PWM:
        raise ValueError(f"{label} curve must reach 100% at or before {CPU_EMERGENCY_C:.0f} C")
    return parsed


def _valid_custom_id(value: Any) -> bool:
    import re
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", value) is not None


def custom_profile_id_from_label(label: str, existing: dict[str, Any]) -> str:
    """Create a readable, unique ID so dashboard users do not need to type one."""
    import re
    normalized = unicodedata.normalize("NFKD", label)
    ascii_name = normalized.encode("ascii", "ignore").decode("ascii").lower()
    base = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-") or "custom-profile"
    base = base[:32].rstrip("-") or "custom-profile"
    used = set(existing)
    candidate = base
    suffix_number = 2
    while candidate in used:
        suffix = f"-{suffix_number}"
        candidate = base[:32 - len(suffix)].rstrip("-") + suffix
        suffix_number += 1
    return candidate


def profile_exists(config: dict[str, Any], profile: str) -> bool:
    if not isinstance(profile, str):
        return False
    if profile in PROFILES:
        return True
    if profile.startswith("custom:"):
        custom_id = profile.split(":", 1)[1]
        return custom_id in config.get("custom_profiles", {})
    return False


def profile_metadata(config: dict[str, Any], profile: str) -> dict[str, Any]:
    if profile in PROFILES:
        return PROFILES[profile]
    if profile.startswith("custom:"):
        custom_id = profile.split(":", 1)[1]
        custom = config.get("custom_profiles", {}).get(custom_id)
        if custom:
            base = dict(PROFILES["balanced"])
            base["label"] = custom.get("label", custom_id)
            base["description"] = "User-defined CPU and GPU temperature curves."
            return base
    raise ValueError(f"unknown cooling profile: {profile!r}")


def validate_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("configuration root must be a JSON object")
    allowed_keys = {"profile", "custom_profiles", "dashboard", "dashboard_port", "poll_seconds", "curves"}
    unknown_keys = set(raw) - allowed_keys
    if unknown_keys:
        raise ValueError("unknown configuration keys: " + ", ".join(sorted(str(x) for x in unknown_keys)))
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if "dashboard" in raw:
        if not isinstance(raw["dashboard"], bool):
            raise ValueError("dashboard must be true or false")
        cfg["dashboard"] = raw["dashboard"]
    if "dashboard_port" in raw:
        if isinstance(raw["dashboard_port"], bool) or not isinstance(raw["dashboard_port"], int):
            raise ValueError("dashboard_port must be an integer")
        port = raw["dashboard_port"]
        if not (1024 <= port <= 65535):
            raise ValueError("dashboard_port must be between 1024 and 65535")
        cfg["dashboard_port"] = port
    if "poll_seconds" in raw:
        if isinstance(raw["poll_seconds"], bool) or not isinstance(raw["poll_seconds"], (int, float)):
            raise ValueError("poll_seconds must be a number")
        poll = float(raw["poll_seconds"])
        if not math.isfinite(poll) or not (1.0 <= poll <= 5.0):
            raise ValueError("poll_seconds must be between 1 and 5")
        cfg["poll_seconds"] = poll

    if "curves" in raw:
        if not isinstance(raw["curves"], dict):
            raise ValueError("curves must be an object")
        unknown_profiles = set(raw["curves"]) - set(PROFILES)
        if unknown_profiles:
            raise ValueError("unknown built-in curve profiles: " + ", ".join(sorted(str(x) for x in unknown_profiles)))
        for profile_name in PROFILES:
            profile_raw = raw["curves"].get(profile_name)
            if profile_raw is None:
                continue
            if not isinstance(profile_raw, dict):
                raise ValueError(f"curves.{profile_name} must be an object")
            unknown_fans = set(profile_raw) - {"cpu", "gpu"}
            if unknown_fans:
                raise ValueError(f"curves.{profile_name} has unknown fan keys: {', '.join(sorted(str(x) for x in unknown_fans))}")
            for fan_name in ("cpu", "gpu"):
                if fan_name in profile_raw:
                    cfg["curves"][profile_name][fan_name] = [
                        [t, pwm] for t, pwm in validate_curve(profile_raw[fan_name], f"{profile_name}.{fan_name}")
                    ]

    custom_raw = raw.get("custom_profiles", {})
    if not isinstance(custom_raw, dict):
        raise ValueError("custom_profiles must be an object")
    if len(custom_raw) > 12:
        raise ValueError("at most 12 custom profiles may be stored")
    for custom_id, custom in custom_raw.items():
        if not _valid_custom_id(custom_id):
            raise ValueError(f"invalid custom profile id {custom_id!r}; use lowercase letters, digits, '-' or '_'")
        if not isinstance(custom, dict):
            raise ValueError(f"custom profile {custom_id!r} must be an object")
        raw_label = custom.get("label", custom_id)
        if not isinstance(raw_label, str):
            raise ValueError(f"custom profile {custom_id!r} label must be text")
        label = raw_label.strip()
        if not label or len(label) > 40:
            raise ValueError(f"custom profile {custom_id!r} label must be 1..40 characters")
        if "cpu" not in custom or "gpu" not in custom:
            raise ValueError(f"custom profile {custom_id!r} needs both cpu and gpu curves")
        cfg["custom_profiles"][custom_id] = {
            "label": label,
            "cpu": [[t, pwm] for t, pwm in validate_curve(custom["cpu"], f"custom_profiles.{custom_id}.cpu")],
            "gpu": [[t, pwm] for t, pwm in validate_curve(custom["gpu"], f"custom_profiles.{custom_id}.gpu")],
        }

    profile = raw.get("profile", "balanced")
    if not isinstance(profile, str):
        raise ValueError("profile must be a string")
    if profile in ("audio", "streaming"):
        profile = "balanced"
    if profile not in PROFILES and not (isinstance(profile, str) and profile.startswith("custom:")
                                         and profile.split(":", 1)[1] in cfg["custom_profiles"]):
        raise ValueError(f"unknown profile {profile!r}")
    cfg["profile"] = profile
    return cfg


def load_config() -> dict[str, Any]:
    with CONFIG_LOCK:
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return validate_config(DEFAULT_CONFIG)
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"cannot read {CONFIG_FILE}: {exc}") from exc
        try:
            return validate_config(raw)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"invalid configuration {CONFIG_FILE}: {exc}") from exc


def save_config(config: dict[str, Any]) -> None:
    cfg = validate_config(config)
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_LOCK:
        fd = -1
        temp_name: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=CONFIG_FILE.parent,
                prefix=".fx505dt-config-", suffix=".tmp", delete=False
            ) as handle:
                fd = handle.fileno()
                temp_name = handle.name
                handle.write(json.dumps(cfg, indent=2, allow_nan=False) + "\n")
                handle.flush()
                os.fsync(fd)
            os.chmod(temp_name, 0o644)
            os.replace(temp_name, CONFIG_FILE)
            temp_name = None
        finally:
            if temp_name is not None:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass

def set_persistent_profile(profile: str) -> None:
    with CONFIG_LOCK:
        cfg = load_config()
        if not profile_exists(cfg, profile):
            raise ValueError(f"unknown profile: {profile}")
        cfg["profile"] = profile
        save_config(cfg)


def save_custom_profile(custom_id: str, label: str, cpu_curve: Any, gpu_curve: Any) -> str:
    if not isinstance(label, str) or not label.strip() or len(label.strip()) > 40:
        raise ValueError("Profile name must contain 1 to 40 characters.")
    with CONFIG_LOCK:
        cfg = load_config()
        if custom_id in (None, ""):
            custom_id = custom_profile_id_from_label(label.strip(), cfg["custom_profiles"])
        if not _valid_custom_id(custom_id):
            raise ValueError("Profile ID must use lowercase letters, digits, '-' or '_' (maximum 32 characters).")
        if custom_id not in cfg["custom_profiles"] and len(cfg["custom_profiles"]) >= 12:
            raise ValueError("The maximum of 12 custom profiles has been reached. Delete one before creating another.")
        cfg["custom_profiles"][custom_id] = {
            "label": label.strip(),
            "cpu": [[t, pwm] for t, pwm in validate_curve(cpu_curve, f"custom {custom_id}.cpu")],
            "gpu": [[t, pwm] for t, pwm in validate_curve(gpu_curve, f"custom {custom_id}.gpu")],
        }
        cfg["profile"] = f"custom:{custom_id}"
        save_config(cfg)
        return cfg["profile"]


def delete_custom_profile(custom_id: str) -> None:
    with CONFIG_LOCK:
        cfg = load_config()
        if custom_id not in cfg["custom_profiles"]:
            raise ValueError(f"Custom profile {custom_id!r} does not exist.")
        del cfg["custom_profiles"][custom_id]
        if cfg["profile"] == f"custom:{custom_id}":
            cfg["profile"] = "balanced"
        save_config(cfg)


def reset_builtin_curves(profile: str = "all") -> None:
    with CONFIG_LOCK:
        cfg = load_config()
        if profile == "all":
            cfg["curves"] = json.loads(json.dumps(DEFAULT_CONFIG["curves"]))
        elif profile in PROFILES:
            cfg["curves"][profile] = json.loads(json.dumps(DEFAULT_CONFIG["curves"][profile]))
        else:
            raise ValueError("Reset target must be Silent, Balanced, Performance or all.")
        save_config(cfg)


def _read_hwmon_max(name_wanted: str) -> Optional[float]:
    readings: list[float] = []
    for hdir in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            name = Path(hdir, "name").read_text(encoding="ascii").strip()
        except OSError:
            continue
        if name != name_wanted:
            continue
        for fpath in glob.glob(os.path.join(hdir, "temp*_input")):
            try:
                celsius = int(Path(fpath).read_text().strip()) / 1000.0
            except (OSError, ValueError):
                continue
            if -20.0 <= celsius <= 130.0:
                readings.append(celsius)
    return max(readings) if readings else None


_cpu_stat_previous: Optional[tuple[int, int]] = None


def read_cpu_load() -> Optional[float]:
    global _cpu_stat_previous
    try:
        parts = Path("/proc/stat").read_text().splitlines()[0].split()
        values = [int(x) for x in parts[1:9]]
        total = sum(values)
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        previous = _cpu_stat_previous
        _cpu_stat_previous = (total, idle)
        if previous is None:
            return None
        dt, di = total - previous[0], idle - previous[1]
        if dt <= 0:
            return None
        return max(0.0, min(100.0, (dt - di) * 100.0 / dt))
    except (OSError, ValueError, IndexError):
        return None


def _read_nvidia() -> tuple[float, Optional[float], Optional[float]]:
    command = ["nvidia-smi", "--query-gpu=temperature.gpu,utilization.gpu,power.draw",
               "--format=csv,noheader,nounits"]
    try:
        proc = subprocess.run(command, check=True, capture_output=True, text=True, timeout=4)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"NVIDIA temperature sensor unavailable: {exc}") from exc
    line = next((x.strip() for x in proc.stdout.splitlines() if x.strip()), "")
    fields = [x.strip() for x in line.split(",")]
    if not fields:
        raise RuntimeError("nvidia-smi returned no sensor data")
    try:
        temp = float(fields[0])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(f"unusable NVIDIA temperature: {line!r}") from exc
    if not (0.0 < temp <= 115.0):
        raise RuntimeError(f"NVIDIA temperature out of expected range: {temp}")
    def optional_float(index: int) -> Optional[float]:
        try:
            value = fields[index]
            if value in ("N/A", "[Not Supported]", ""):
                return None
            number = float(value)
            return number if math.isfinite(number) else None
        except (ValueError, IndexError):
            return None
    return temp, optional_float(1), optional_float(2)


def read_temperatures() -> Temps:
    cpu = _read_hwmon_max("k10temp")
    if cpu is None or not (0.0 < cpu <= 115.0):
        raise RuntimeError("k10temp CPU sensor missing or implausible")
    gpu, nvidia_util, nvidia_power = _read_nvidia()
    apu_edge = _read_hwmon_max("amdgpu")
    if apu_edge is not None:
        if not (0.0 < apu_edge <= 115.0):
            raise RuntimeError(f"AMD edge temperature implausible: {apu_edge}")
        cpu = max(cpu, apu_edge)
    nvme = _read_hwmon_max("nvme")
    if nvme is not None and not (0.0 < nvme <= 115.0):
        raise RuntimeError(f"NVMe temperature implausible: {nvme}")
    return Temps(cpu, gpu, nvme, apu_edge, nvidia_util, nvidia_power, read_cpu_load())


def describe_fan_rpm_telemetry(value: Optional[int]) -> str:
    """Describe raw ASUS tachometer data without treating it as proof of fan health."""
    if value is None:
        return "N/A (not reported; this is a telemetry limitation, not proof the fan is stopped)"
    if value == 0:
        return "0 RPM reported (firmware tach data may be inaccurate; not proof the fan is stopped)"
    return f"{value} RPM reported (best-effort firmware telemetry; not a fan-health guarantee)"


def _read_asus_hwmon() -> dict[str, Optional[int]]:
    result: dict[str, Optional[int]] = {"cpu_fan_rpm": None, "gpu_fan_rpm": None,
                                       "pwm1": None, "pwm1_enable": None,
                                       "pwm2": None, "pwm2_enable": None}
    for hdir in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if Path(hdir, "name").read_text().strip() != "asus":
                continue
        except OSError:
            continue
        mapping = {"fan1_input": "cpu_fan_rpm", "fan2_input": "gpu_fan_rpm",
                   "pwm1": "pwm1", "pwm1_enable": "pwm1_enable",
                   "pwm2": "pwm2", "pwm2_enable": "pwm2_enable"}
        for filename, key in mapping.items():
            try:
                value = int(Path(hdir, filename).read_text().strip())
                result[key] = value if value >= 0 else None
            except (OSError, ValueError):
                result[key] = None
    return result


def _acpi_call_raw(expression: str) -> str:
    if not ACPI_CALL.exists():
        raise RuntimeError("/proc/acpi/call is missing; install/load acpi_call")
    ACPI_LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(ACPI_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with ACPI_CALL.open("w", encoding="ascii") as handle:
            handle.write(expression + "\n")
        raw = ACPI_CALL.read_text(encoding="ascii", errors="replace")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    result = normalise_acpi_output(raw, expression)
    return result


def _acpi_call(expression: str, accepted: tuple[str, ...] = ("0x0", "0x1")) -> str:
    result = _acpi_call_raw(expression)
    if result.lower() not in tuple(x.lower() for x in accepted):
        raise RuntimeError(f"unexpected ACPI return for {expression!r}: {result!r}")
    return result


def read_ec_flags() -> tuple[int, int]:
    values: list[int] = []
    for address in ("0x0521", "0x0522"):
        raw_result = _acpi_call_raw(f"\\_SB.PCI0.SBRG.EC0.RR_M {address}")
        result = normalise_acpi_output(raw_result, f"RR_M {address}")
        try:
            value = int(result, 16)
        except ValueError as exc:
            raise RuntimeError(f"cannot parse EC register {address}: {result!r}") from exc
        if not (0 <= value <= 0xFF):
            raise RuntimeError(f"EC register {address} returned out-of-range value {result!r}")
        values.append(value)
    return values[0], values[1]


def detect_competing_fan_tools() -> list[tuple[int, str]]:
    """Best-effort detection of other fan managers that may write the ASUS EC.

    We only warn: monitoring-only installations may be harmless, and stopping
    another service automatically would be surprising and unsafe. The user must
    ensure that no other utility controls this laptop's ASUS fan channels.
    """
    found: list[tuple[int, str]] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip().lower()
            if comm in COMPETING_FAN_TOOL_NAMES:
                found.append((int(entry.name), comm))
                continue
            raw = (entry / "cmdline").read_bytes()
            args = [x.decode(errors="replace") for x in raw.split(b"\0") if x]
            base_names = {Path(arg).name.lower() for arg in args[:3]}
            match = next((name for name in COMPETING_FAN_TOOL_NAMES if name in base_names), None)
            if match:
                found.append((int(entry.name), match))
        except (OSError, PermissionError, ValueError):
            continue
    return sorted(set(found))


def log_competing_fan_tools() -> list[tuple[int, str]]:
    found = detect_competing_fan_tools()
    if found:
        details = ", ".join(f"{name} (PID {pid})" for pid, name in found)
        LOG.warning("Other fan-management process(es) detected: %s. They may compete for ASUS EC control.", details)
    return found


def require_exclusive_fan_control() -> None:
    """Fail closed if another known fan manager is running.

    This is stricter than a warning because simultaneous writers can alter the
    same EC state between our write and read-back. The user must stop the other
    manager explicitly; this program never kills or disables another service.
    """
    found = log_competing_fan_tools()
    if found:
        details = ", ".join(f"{name} (PID {pid})" for pid, name in found)
        extra = ""
        if any(name == "coolercontrold" for _, name in found):
            extra = (" For CoolerControl, disabling the service alone does not stop a daemon "
                     "that is already running; use 'sudo systemctl disable --now coolercontrold.service' "
                     "and confirm it is inactive.")
        raise RuntimeError(
            "another fan-management process is running: " + details + ". "
            "Stop its background fan-control daemon before starting FX505DT Fan Controller. "
            "Monitoring-only interfaces can also be detected; close them for the live test. "
            "The controller will not stop another application's service automatically." + extra
        )


def check_live_compatibility() -> None:
    check_model()
    check_supported_distro()
    bios = _read_text("/sys/class/dmi/id/bios_version")
    if bios != TESTED_BIOS_VERSION:
        raise RuntimeError(f"live PWM control is only verified on BIOS {TESTED_BIOS_VERSION}; detected {bios!r}")


def _reload_firmware_fan_table(policy: int = 2) -> str:
    """Reload the ASUS fan table before replaying the EC initialization writes."""
    if policy not in (0, 1, 2):
        raise ValueError(f"invalid ASUS thermal policy {policy}")
    try:
        if THERMAL_POLICY_FILE.exists():
            THERMAL_POLICY_FILE.write_text(f"{policy}\n", encoding="ascii")
            # Read back the sysfs value. Some kernels expose a write-only or
            # asynchronously updated attribute, so failure to read is not fatal.
            try:
                observed = THERMAL_POLICY_FILE.read_text(encoding="ascii").strip()
                if observed and int(observed) != policy:
                    LOG.warning("Thermal profile read-back is %r after requesting %d", observed, policy)
            except Exception:
                LOG.debug("Thermal profile read-back unavailable", exc_info=True)
            return f"throttle_thermal_policy={policy}"
    except OSError as exc:
        LOG.warning("Could not reload fan table through %s: %s", THERMAL_POLICY_FILE, exc)
    if policy == 2:
        # Fallback only if the sysfs interface is unavailable. This call is
        # deliberately before WR_M writes; acpi_call 1.2.2 must not call ECDT.
        result = _acpi_call("\\_SB.PCI0.SBRG.EC0.PTP2", accepted=("0x0", "0x1"))
        return f"PTP2 ({result})"
    raise RuntimeError("ASUS throttle_thermal_policy is unavailable and only PTP2 fallback is supported")


def _replay_ec_fan_initialisation() -> tuple[int, int]:
    """Replay the fan-related EC_W(3) register subset known to work on this BIOS.

    0x03E4/0x03E5 are intentionally not written: later table analysis indicates
    these are read as thermal trip/passive limits. Altering them is outside the
    scope of fan-speed control.
    """
    for address, value in EC_REPAIR_WRITES:
        _acpi_call(f"\\_SB.PCI0.SBRG.EC0.WR_M {address} {value}")
    time.sleep(EC_WRITE_SETTLE_SECONDS)
    return read_ec_flags()


def _ec_flags_are_clear(flags: tuple[int, int]) -> bool:
    return not ((flags[0] & 0x40) or (flags[1] & 0x40))


def _verify_ec_flags_stable(samples: int = EC_VERIFY_SAMPLES,
                            interval: float = EC_VERIFY_INTERVAL_SECONDS) -> tuple[bool, tuple[int, int]]:
    """Require consecutive clear readings across a short observation window."""
    if samples < 1 or interval < 0:
        raise ValueError("EC verification requires at least one sample and a non-negative interval")
    last = (0, 0)
    for index in range(samples):
        last = read_ec_flags()
        if not _ec_flags_are_clear(last):
            return False, last
        notify_systemd("WATCHDOG=1\nSTATUS=Confirming embedded fan-controller state")
        if index + 1 < samples:
            time.sleep(interval)
    return True, last


def _verify_ec_flags_settle_window(duration: Optional[float] = None,
                                   interval: float = EC_POST_RESET_VERIFY_INTERVAL_SECONDS) -> tuple[bool, tuple[int, int]]:
    """Catch delayed BIOS reassertion before allowing quiet manual PWM.

    The user's FX505DT repeatedly returned to 0xFC/0xFD about 17 seconds after
    a short successful readback. A few immediate samples were therefore not a
    sufficient proof that the EC stayed repaired. This bounded settling window
    keeps the controller in recovery until the flags remain clear throughout.
    """
    if duration is None:
        duration = EC_POST_RESET_VERIFY_SECONDS
    if duration < 0 or interval <= 0:
        raise ValueError("EC settling verification duration/interval is invalid")
    samples = max(1, int(math.ceil(duration / interval)) + 1)
    last = (0, 0)
    LOG.info(
        "BIOS/EC stability check: waiting up to %.0f seconds for the firmware flags to stay clear. "
        "Adaptive fan-curve requests are paused during this check; firmware/failsafe cooling remains in control. "
        "Please wait. The selected curve can start only after EC verification and temperature checks pass.",
        duration,
    )
    for index in range(samples):
        last = read_ec_flags()
        if not _ec_flags_are_clear(last):
            return False, last
        elapsed = min(int(round(index * interval)), int(round(duration)))
        if elapsed > 0 and elapsed % 10 == 0:
            LOG.info("Still checking BIOS/EC stability: %d/%d seconds elapsed. Your selected fan curves remain paused; please wait.",
                     elapsed, int(round(duration)))
        notify_systemd("WATCHDOG=1\nSTATUS=BIOS/EC stability check %d/%d seconds; fan curves paused" %
                       (elapsed, int(round(duration))))
        if index + 1 < samples:
            time.sleep(interval)
    return True, last


def read_ec_forced_full_state() -> Optional[bool]:
    """True means firmware full-on flags are set; None means state is unreadable."""
    try:
        return not _ec_flags_are_clear(read_ec_flags())
    except Exception:
        return None


def reset_ec_fan_state(policy: int = 2, attempts: int = EC_RESET_MAX_ATTEMPTS,
                        settle_window: bool = True) -> tuple[int, int]:
    """Reload the fan table, replay EC init values, then verify short and delayed stability.

    The BIOS may reassert bit 6 asynchronously. A successful immediate readback
    is not enough: adaptive PWM is prohibited until the registers remain clear
    through the settling window. Retries are bounded and each attempt reloads
    the table before replaying WR_M values.
    """
    if attempts < 1 or attempts > 8:
        raise ValueError("EC reset attempts must be between 1 and 8")
    check_live_compatibility()
    last_flags: tuple[int, int] = (0, 0)
    for attempt in range(1, attempts + 1):
        notify_systemd("WATCHDOG=1\nSTATUS=Reloading ASUS fan table")
        source = _reload_firmware_fan_table(policy)
        time.sleep(EC_TABLE_SETTLE_SECONDS)
        last_flags = _replay_ec_fan_initialisation()
        notify_systemd("WATCHDOG=1\nSTATUS=Verifying embedded fan-controller state")
        if _ec_flags_are_clear(last_flags):
            stable, verified_flags = _verify_ec_flags_stable()
            last_flags = verified_flags
            if stable and settle_window:
                log_ec_recovery_detail(logging.INFO,
                    "Immediate EC verification passed; monitoring for delayed BIOS reassertion for %.0f seconds.",
                    EC_POST_RESET_VERIFY_SECONDS)
                held, settled_flags = _verify_ec_flags_settle_window()
                last_flags = settled_flags
                stable = held
                if not held:
                    log_ec_recovery_detail(logging.WARNING,
                        "BIOS reasserted the EC full-on flag during the settling window: CPU=%#04x GPU=%#04x.",
                        last_flags[0], last_flags[1])
            if stable:
                log_ec_recovery_detail(logging.INFO,
                    "EC fan registers reinitialised via %s and verified; CPU=%#04x GPU=%#04x.",
                    source, last_flags[0], last_flags[1])
                return last_flags
            if _ec_flags_are_clear(last_flags):
                log_ec_recovery_detail(logging.WARNING,
                    "EC flags did not pass the complete stability window; last CPU=%#04x GPU=%#04x.",
                    last_flags[0], last_flags[1])
        else:
            log_ec_recovery_detail(logging.WARNING,
                "EC full-on flags remain after recovery attempt %d/%d: CPU=%#04x GPU=%#04x.",
                attempt, attempts, last_flags[0], last_flags[1])
        if attempt < attempts:
            backoff = EC_RESET_BACKOFF_SECONDS[min(attempt - 1, len(EC_RESET_BACKOFF_SECONDS) - 1)]
            log_ec_recovery_detail(logging.WARNING,
                "Recovery attempt %d/%d did not hold; retrying in %.1f seconds.",
                attempt, attempts, backoff)
            notify_systemd("WATCHDOG=1\nSTATUS=Waiting to retry EC recovery")
            time.sleep(backoff)
    raise RuntimeError(f"EC full-on flags did not remain clear after {attempts} recovery attempts: "
                       f"CPU={last_flags[0]:#04x}, GPU={last_flags[1]:#04x}")


def repair_ec_flags_if_needed() -> bool:
    """Check flags and make one bounded repair attempt; caller owns retry scheduling."""
    check_live_compatibility()
    first = read_ec_flags()
    if _ec_flags_are_clear(first):
        stable, confirmed = _verify_ec_flags_stable(
            samples=EC_CLEAR_CONFIRM_SAMPLES,
            interval=EC_CLEAR_CONFIRM_INTERVAL_SECONDS,
        )
        if stable:
            return False
        log_ec_recovery_detail(logging.WARNING,
            "EC full-on state changed during clear-state confirmation: CPU=%#04x GPU=%#04x.",
            confirmed[0], confirmed[1])
        first = confirmed
    log_ec_recovery_detail(logging.WARNING,
        "BIOS EC full-on indicator detected: CPU=%#04x GPU=%#04x; "
        "reloading the fan table and replaying fan-controller initialization.", first[0], first[1])
    # One long-window attempt per controller retry cycle avoids a blocking burst
    # of several resets. The main loop stays alive and retries after a pause.
    after_cpu, after_gpu = reset_ec_fan_state(policy=2, attempts=1, settle_window=True)
    log_ec_recovery_detail(logging.WARNING,
        "EC fan-control state restored and stable: CPU=%#04x GPU=%#04x.", after_cpu, after_gpu)
    return True

def set_fan_pwm(index: int, pwm: int) -> None:
    if index not in (1, 2) or not (MIN_PWM <= pwm <= MAX_PWM):
        raise ValueError("fan index/PWM outside guarded range")
    _acpi_call(f"\\_SB.PCI0.SBRG.EC0.SF_A 0x{index:02x} 0x{pwm:02x}", accepted=("0x0",))


def request_full_fans(reason: str) -> bool:
    """Request maximum PWM only after the exact supported platform is verified."""
    try:
        check_live_compatibility()
    except Exception as exc:
        LOG.critical("Refusing ACPI fan writes on an unsupported or unidentified platform: %s", exc)
        return False
    LOG.critical("%s; requesting maximum PWM on both fans.", reason)
    ok = True
    for index in (1, 2):
        try:
            _acpi_call(f"\\_SB.PCI0.SBRG.EC0.SF_A 0x{index:02x} 0xff", accepted=("0x0",))
        except Exception as exc:
            ok = False
            LOG.critical("Could not request full PWM for fan %d: %s", index, exc)
    return ok


def ensure_safety_cooling(reason: str) -> tuple[bool, bool]:
    """Ensure a full-cooling state without touching an unsupported platform.

    Returns (cooling_requested_or_firmware_forced, firmware_forced_full).
    When EC bit 6 is set, the BIOS already reports its Full On state; issuing
    another direct SF_A 0xff write is redundant and can interfere with repair.
    """
    try:
        check_live_compatibility()
    except Exception as exc:
        LOG.critical("Cannot safely request fan cooling on an unsupported or unidentified platform: %s", exc)
        return False, False
    forced = read_ec_forced_full_state()
    if forced is True:
        log_ec_recovery_detail(logging.WARNING,
            "BIOS/EC is reporting its Full On state during %s. The firmware is retaining fan control; the controller is monitoring and will not send quiet PWM until the EC state is verified.",
            reason)
        return True, True
    return request_full_fans(reason), False


def restore_firmware_auto(settle_window: bool = True) -> bool:
    """Restore ASUS firmware Silent control.

    Normal recovery keeps the full delayed-reassertion watch. Foreground shutdown
    performs immediate multi-sample verification only, so Ctrl+C does not leave
    the process waiting through the full 30-second observation window. Firmware
    can still reassert its flags later after the controller has exited.
    """
    try:
        check_live_compatibility()
        if not settle_window:
            LOG.info("Fast shutdown restore requested: using immediate EC verification and skipping the 30-second delayed-reassertion watch; the BIOS may still reassert after exit.")
        flags = reset_ec_fan_state(policy=2, attempts=EC_RESET_MAX_ATTEMPTS, settle_window=settle_window)
        log_ec_recovery_detail(logging.WARNING,
            "Restored ASUS firmware automatic Silent profile; EC flags CPU=%#04x GPU=%#04x.",
            flags[0], flags[1])
        return True
    except Exception as exc:
        if isinstance(exc, RuntimeError) and is_expected_ec_flag_state_error(exc):
            log_ec_recovery_detail(logging.CRITICAL, "Firmware automatic-mode restore has not reached a stable EC state: %s", exc)
        else:
            LOG.critical("Firmware automatic-mode restore failed: %s", exc)
        # If bit 6 is currently set, BIOS itself reports forced-full operation.
        # Do not send an extra SF_A 0xff write: it is redundant and could
        # interfere with the next EC reinitialisation attempt. If EC status is
        # unreadable/clear, make a best-effort maximum-PWM request instead.
        ensure_safety_cooling("firmware automatic-mode restore failure")
        return False


def check_ec_health() -> tuple[bool, bool, str]:
    """Return (healthy, repaired, error); never let a recoverable EC fault crash the loop."""
    try:
        repaired = repair_ec_flags_if_needed()
        return True, repaired, ""
    except Exception as exc:
        return False, False, str(exc)

def interpolate(temp: float, curve: list[tuple[float, int]]) -> int:
    if temp <= curve[0][0]:
        return curve[0][1]
    if temp >= curve[-1][0]:
        return curve[-1][1]
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if t0 <= temp <= t1:
            fraction = (temp - t0) / (t1 - t0)
            return int(round(p0 + fraction * (p1 - p0)))
    return curve[-1][1]


def rise_limit_for(temp: float, profile_name: str) -> int:
    limits = PROFILES.get(profile_name, PROFILES["balanced"])["rise_steps"]
    if temp >= 77.0:
        return limits[3]
    if temp >= 73.0:
        return limits[2]
    if temp >= 68.0:
        return limits[1]
    return limits[0]


def slew(current: Optional[int], target: int, rise_limit: int, fall_limit: int) -> int:
    if current is None:
        return target
    if target > current:
        return min(target, current + rise_limit)
    if target < current:
        return max(target, current - fall_limit)
    return current


def derive_fan_temperatures(cpu: float, gpu: float, nvme: Optional[float]) -> tuple[float, float]:
    nvme_contribution = None if nvme is None else nvme - NVME_COUPLING_OFFSET_C
    cpu_inputs = [cpu, gpu - CROSS_COUPLING_C]
    gpu_inputs = [gpu, cpu - CROSS_COUPLING_C]
    if nvme_contribution is not None:
        cpu_inputs.append(nvme_contribution)
        gpu_inputs.append(nvme_contribution)
    return max(cpu_inputs), max(gpu_inputs)


def _profile_curves(config: dict[str, Any], profile: str) -> tuple[list[tuple[float, int]], list[tuple[float, int]]]:
    if profile in PROFILES:
        raw = config["curves"][profile]
    elif profile.startswith("custom:"):
        custom_id = profile.split(":", 1)[1]
        raw = config["custom_profiles"][custom_id]
    else:
        raise ValueError(f"unknown cooling profile: {profile!r}")
    return (validate_curve(raw["cpu"], f"{profile}.cpu"),
            validate_curve(raw["gpu"], f"{profile}.gpu"))


def _run_text(command: list[str], timeout: float = 4.0) -> Optional[str]:
    try:
        p = subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
        return p.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return "unavailable"


def format_optional_temperature(value: Optional[float]) -> str:
    """Format an optional Celsius reading consistently for logs and status text."""
    if value is None:
        return "n/a"
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(numeric):
        return "n/a"
    return f"{numeric:.1f} C"


def format_pwm(value: Optional[int]) -> str:
    """Format a requested PWM safely; None means no accepted request is known."""
    if value is None:
        return "N/A"
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return "N/A"
    if not (MIN_PWM <= numeric <= MAX_PWM):
        return "N/A"
    return f"{numeric} ({numeric * 100.0 / 255.0:.1f}%)"


def log_high_temperature_warning(alert: str, temps: Temps) -> None:
    """Log a pre-alarm without inline format strings that can crash the control loop."""
    LOG.warning("%s: CPU %.1f C, NVIDIA %.1f C, NVMe %s",
                alert, temps.cpu, temps.gpu, format_optional_temperature(temps.nvme))


def read_os_release() -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in OS_RELEASE_FILE.read_text(encoding="utf-8").splitlines():
            if "=" not in line or line.startswith("#"):
                continue
            key, value = line.split("=", 1)
            values[key] = value.strip().strip('"').strip("'")
    except OSError:
        return {}
    return values


def supported_platform_description() -> str:
    values = read_os_release()
    return f"{values.get('NAME', 'unknown')} {values.get('VERSION_ID', '')}".strip()


def check_supported_distro() -> None:
    values = read_os_release()
    if values.get("ID", "").lower() != "debian" or values.get("VERSION_ID") != "13":
        detected = supported_platform_description()
        raise RuntimeError(
            "live fan control is currently supported only on Debian 13 (Trixie); "
            f"detected {detected!r}. Other distributions are not yet validated."
        )


def check_model() -> str:
    product = _read_text("/sys/class/dmi/id/product_name")
    if MODEL_TOKEN not in product.upper():
        raise RuntimeError(f"This controller is intended for {MODEL_TOKEN}; detected {product!r}")
    return product


def acquire_instance_lock() -> int:
    INSTANCE_LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(INSTANCE_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise RuntimeError("another fan-controller process is already running") from exc
    return fd


def mark_control_ownership() -> None:
    """Record that this controller may have changed EC/fan state.

    The marker lives in /run so systemd ExecStopPost can distinguish a service
    that actually began hardware initialization from a process that refused to
    start before touching the EC (for example, because CoolerControl is active).
    """
    OWNERSHIP_MARKER.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(OWNERSHIP_MARKER, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.write(fd, f"pid={os.getpid()}\nversion={VERSION}\n".encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)


def clear_control_ownership() -> None:
    try:
        OWNERSHIP_MARKER.unlink()
    except FileNotFoundError:
        pass


def has_control_ownership() -> bool:
    return OWNERSHIP_MARKER.is_file()


def boot_suspend_offset() -> Optional[float]:
    if not hasattr(time, "CLOCK_BOOTTIME"):
        return None
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
    except (OSError, AttributeError):
        return None


def notify_systemd(message: str) -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
    except OSError:
        LOG.debug("systemd notification unavailable", exc_info=True)


def atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as handle:
            temp_name = handle.name
            handle.write(json.dumps(data, indent=2, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, path)
        temp_name = None
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


class HistoryWriter:
    def __init__(self, path: Path = HISTORY_FILE) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        if not self.path.exists():
            with self.path.open("w", newline="", encoding="utf-8") as f:
                csv.DictWriter(f, fieldnames=HISTORY_FIELDS).writeheader()

    def append(self, row: dict[str, Any]) -> None:
        with self.lock:
            try:
                if self.path.exists() and self.path.stat().st_size > HISTORY_MAX_BYTES:
                    oldest = self.path.with_suffix(".csv.2")
                    middle = self.path.with_suffix(".csv.1")
                    oldest.unlink(missing_ok=True)
                    if middle.exists():
                        os.replace(middle, oldest)
                    os.replace(self.path, middle)
                    with self.path.open("w", newline="", encoding="utf-8") as f:
                        csv.DictWriter(f, fieldnames=HISTORY_FIELDS).writeheader()
                with self.path.open("a", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDS, extrasaction="ignore")
                    writer.writerow(row)
            except OSError as exc:
                LOG.warning("Could not append telemetry history: %s", exc)


def read_history(limit: int = 300) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        with HISTORY_FILE.open("r", newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))[-max(1, min(limit, 2000)):]
    except OSError:
        return []
    for row in rows:
        for key in HISTORY_FIELDS:
            if key not in row:
                row[key] = ""
    return rows


def mark_status_stale(data: dict[str, Any], now_epoch: Optional[float] = None) -> dict[str, Any]:
    """Flag old state rather than presenting a frozen dashboard as live."""
    now_value = time.time() if now_epoch is None else now_epoch
    updated = data.get("updated_epoch")
    try:
        age = now_value - float(updated)
    except (TypeError, ValueError):
        age = math.inf
    if age > max(10.0, POLL_SECONDS * 5.0) and data.get("mode") not in ("not-running", "stale"):
        data = dict(data)
        data["mode"] = "stale"
        data["alert"] = "Controller status is stale; check the daemon before relying on manual fan control."
    return data


def _read_status_file() -> dict[str, Any]:
    try:
        data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("status root is not an object")
        return mark_status_stale(data)
    except (OSError, json.JSONDecodeError, ValueError):
        try:
            profile = load_config()["profile"]
        except Exception:
            profile = "balanced"
        return {"version": VERSION, "mode": "not-running", "profile": profile,
                "message": "Controller is not running or status is not yet available."}


def _write_status(snapshot: RuntimeSnapshot, data: dict[str, Any]) -> None:
    with snapshot.lock:
        snapshot.data = data
    try:
        atomic_json(STATUS_FILE, data)
    except OSError as exc:
        LOG.warning("Could not write runtime status: %s", exc)


DASHBOARD_HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<title>FX505DT Fan Controller</title>
<style>
:root{color-scheme:dark;--bg:#0d131b;--panel:#151f2c;--panel2:#101923;--line:#29394d;--text:#eaf1f8;--muted:#9aabba;--green:#73d6a0;--amber:#f2c56b;--red:#f07878;--blue:#85baff;--purple:#c3a5ff}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 12% 0%,#1a2a3a 0,transparent 38%),var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}.wrap{max-width:1180px;margin:auto;padding:26px 22px 40px}.top{display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:18px}.brand{display:flex;align-items:center;gap:13px}.brand-mark{width:42px;height:42px;border-radius:13px;display:grid;place-items:center;background:linear-gradient(145deg,#244837,#1d3448);border:1px solid #426b62;color:#b9f1d0;font-weight:800;letter-spacing:-1px}.muted,.sub,.small,.hint{color:var(--muted)}h1{font-size:23px;line-height:1.15;margin:0}h2{font-size:16px;margin:0 0 13px}.version{font-size:12px;color:var(--muted);margin-top:4px}.pill{border:1px solid var(--line);border-radius:999px;padding:7px 12px;color:var(--green);font-size:12px;letter-spacing:.04em;background:#14251e}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px;margin:14px 0}.card,.panel{background:linear-gradient(180deg,var(--panel),#131d29);border:1px solid var(--line);border-radius:15px;padding:16px;box-shadow:0 10px 24px #00000014}.card .value{font-size:30px;font-weight:680;letter-spacing:-.04em;margin:4px 0}.sub{font-size:12px}.panel{margin-top:13px}.panel-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}.panel-head h2{margin:0}.tag{font-size:11px;padding:4px 8px;border:1px solid var(--line);border-radius:999px;color:var(--muted)}.field{display:flex;flex-direction:column;gap:6px;margin:8px 0;color:var(--muted);font-size:12px}.field input,.field select,select,input{width:100%;background:#0d151f;color:var(--text);border:1px solid var(--line);border-radius:9px;padding:10px 11px;font:14px system-ui,sans-serif;outline:none}.field input:focus,.field select:focus,select:focus,input:focus{border-color:var(--blue);box-shadow:0 0 0 3px #85baff22}.profile-row{display:grid;grid-template-columns:minmax(220px,360px) 1fr;gap:15px;align-items:end}.profile-info{min-height:44px;color:var(--muted);font-size:13px;padding:7px 0}.bar{height:8px;background:#0a1017;border-radius:20px;overflow:hidden;margin-top:8px;border:1px solid #263648}.fill{height:100%;background:linear-gradient(90deg,#4b9fc2,#85baff);width:0;transition:width .25s}.request-meta{display:flex;justify-content:space-between;gap:8px;align-items:center}.notice{border:1px solid #65512e;background:#292215;color:#f5dba4;border-radius:11px;padding:11px 14px;margin:12px 0;font-size:13px;line-height:1.55}.notice.safe{border-color:#315c48;background:#14271f;color:#bcebd0}.notice strong{color:inherit}.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}.small{font-size:12px;line-height:1.6}.hint{font-size:12px;margin:6px 0}.status{margin-top:10px;color:var(--muted);font-size:13px;min-height:20px}.alert{color:var(--amber);white-space:pre-wrap}.hidden{display:none!important}.actions{display:flex;gap:9px;flex-wrap:wrap;margin-top:12px}button{background:#263449;border:1px solid #3a4b60;color:var(--text);border-radius:9px;padding:9px 13px;cursor:pointer;font:600 13px system-ui,sans-serif;transition:transform .12s,border-color .12s,background .12s}button:hover:not(:disabled){transform:translateY(-1px);border-color:#6984a1}button.primary{background:#1c4937;border-color:#39775c}button.danger{background:#482a31;border-color:#74404b}button:disabled{opacity:.48;cursor:not-allowed}.row{display:grid;grid-template-columns:1fr 1fr;gap:12px}canvas{display:block;width:100%;height:auto;max-height:270px;background:#0d151f;border:1px solid var(--line);border-radius:11px}.section-gap{margin-top:13px}.editor-grid{display:grid;grid-template-columns:1fr 1fr;gap:13px;align-items:start}.curve-card{border:1px solid var(--line);border-radius:13px;padding:12px;background:linear-gradient(180deg,#121d29,#0e1721)}.curve-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;flex-wrap:wrap}.curve-head strong{font-size:14px}.curve-head span{font-size:11px;color:var(--muted)}.curve-svg{display:block;width:100%;height:auto;margin-top:8px;touch-action:none;user-select:none;overflow:visible}.curve-svg text{font:11px system-ui,sans-serif;fill:var(--muted)}.curve-grid{stroke:#2c3b4e;stroke-width:1;stroke-dasharray:3 4}.curve-line{fill:none;stroke-width:3.5;stroke-linecap:round;stroke-linejoin:round}.curve-point{stroke:#0d151f;stroke-width:2.5;cursor:grab;outline:none}.curve-point:active{cursor:grabbing}.curve-point:focus{stroke:#fff;stroke-width:3.5}.live-line{stroke:#fff;stroke-width:1.7;stroke-dasharray:5 5;opacity:.72}.live-dot{stroke:#fff;stroke-width:2.5}.live-label{font-size:11px!important;fill:#fff!important;font-weight:700}.curve-legend{display:flex;gap:12px;flex-wrap:wrap;margin-top:7px;font-size:11px;color:var(--muted)}.legend-dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px}.live-reading{font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;color:#d4e4f5;background:#0b141e;border:1px solid #29394d;border-radius:8px;padding:7px 9px;margin-top:7px}.dirty{color:var(--amber)}.status.success{color:var(--green)}.status.error{color:#ffaaaa}.expert-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:9px}.expert-item{padding:10px;border:1px solid var(--line);border-radius:9px;background:#101923}.expert-item strong{display:block;font-size:12px}.expert-item span{font-size:13px;color:var(--muted)}.checkrow{display:flex;align-items:center;gap:8px}.checkrow input{width:auto}.footer{margin-top:18px;color:var(--muted);font-size:12px;text-align:center}.empty{color:var(--muted);font-size:13px;padding:12px 0}.profile-help{font-size:12px;color:var(--muted)}
@media(max-width:760px){.row,.editor-grid,.profile-row{grid-template-columns:1fr}.wrap{padding:14px}.card .value{font-size:26px}.brand-mark{width:38px;height:38px}}
</style>
</head>
<body><main class="wrap">
<header class="top"><div class="brand"><div class="brand-mark">FX</div><div><h1>FX505DT Fan Controller</h1><div class="version">v__VERSION__ · local dashboard · this laptop only</div></div></div><div class="pill" id="mode">CONNECTING…</div></header>
<div id="stateNotice" class="notice hidden" role="status" aria-live="polite"></div>
<section class="grid">
 <article class="card"><div class="sub">CPU / AMD APU</div><div class="value" id="cpu">—</div><div class="sub" id="cpuLoad">CPU load —</div></article>
 <article class="card"><div class="sub">NVIDIA GPU</div><div class="value" id="gpu">—</div><div class="sub" id="gpuLoad">GPU load —</div></article>
 <article class="card"><div class="sub">NVMe SSD</div><div class="value" id="nvme">—</div><div class="sub">Drive temperature</div></article>
 <article class="card"><div class="sub">Fan RPM report</div><div class="value" id="rpm">—</div><div class="sub">CPU / GPU · raw firmware telemetry</div></article>
</section>
<div class="notice safe"><strong>About fan RPM:</strong> The BIOS may report <strong>0 RPM</strong> or <strong>N/A</strong> while a fan is physically spinning. That number is not used by the control algorithm and is not a reliable fan-health test. Check airflow at both exhausts and watch temperatures during supervised testing.</div>
<section class="panel"><div class="panel-head"><h2>Cooling profile</h2><span class="tag">Saved automatically</span></div><div class="profile-row"><label class="field" for="profileSelect">Active profile<select id="profileSelect"><option>Loading profiles…</option></select></label><div class="profile-info" id="profileInfo">Choose a profile. Default · Balanced is the recommended starting point.</div></div><div class="profile-help">Your selected profile is remembered after reboot. “Default · Balanced” is the normal recommended default.</div></section>
<section class="grid">
 <article class="card"><div class="request-meta"><div class="sub">CPU fan request</div><span class="tag" id="cpuPwm">—</span></div><div class="value" id="cpuPwmLarge">—</div><div class="bar"><div class="fill" id="cpuBar"></div></div><div class="sub">Requested duty · not measured RPM</div></article>
 <article class="card"><div class="request-meta"><div class="sub">GPU fan request</div><span class="tag" id="gpuPwm">—</span></div><div class="value" id="gpuPwmLarge">—</div><div class="bar"><div class="fill" id="gpuBar"></div></div><div class="sub">Requested duty · not measured RPM</div></article>
</section>
<section class="panel"><div class="panel-head"><h2>Temperature history</h2><span class="tag">Recent readings</span></div><canvas id="chart" width="1000" height="250"></canvas><div class="small">Recent CPU, NVIDIA and NVMe readings. Stored locally on this laptop.</div></section>
<section class="panel section-gap"><div class="panel-head"><h2>Curve editor</h2><span class="tag" id="curveDirtyTag">Saved curve</span></div>
 <p class="small">Drag the points to shape how each fan responds to temperature. The graphs automatically focus on the useful temperature range, and extend the curve left and right to show the controller’s behaviour outside the first and last points. The vertical dashed marker follows the live control temperature; its dot shows what the selected curve would request at that temperature.</p>
 <div class="row"><label class="field" for="customLabel">Custom profile name<input id="customLabel" maxlength="40" placeholder="My quiet profile" autocomplete="off"></label><div class="field"><span>Save behaviour</span><div class="profile-help" id="saveHelp">Choose a built-in profile to use it as a starting point. Saving creates a named custom profile. Selecting an existing custom profile and saving updates it.</div></div></div>
 <div class="editor-grid">
  <div class="curve-card"><div class="curve-head"><strong>CPU fan curve</strong><span>Green · drag points / arrow keys</span></div><svg id="cpuGraph" class="curve-svg" viewBox="0 0 600 285" aria-label="CPU fan curve editor"></svg><div class="curve-legend"><span><i class="legend-dot" style="background:#73d6a0"></i>Curve</span><span><i class="legend-dot" style="background:#fff"></i>Live temperature</span></div><div id="cpuLive" class="live-reading">Live input: waiting for temperature data…</div></div>
  <div class="curve-card"><div class="curve-head"><strong>GPU fan curve</strong><span>Blue · drag points / arrow keys</span></div><svg id="gpuGraph" class="curve-svg" viewBox="0 0 600 285" aria-label="GPU fan curve editor"></svg><div class="curve-legend"><span><i class="legend-dot" style="background:#85baff"></i>Curve</span><span><i class="legend-dot" style="background:#fff"></i>Live temperature</span></div><div id="gpuLive" class="live-reading">Live input: waiting for temperature data…</div></div>
 </div>
 <div class="hint">The minimum request is 50/255 (about 19.6%). PWM cannot decrease as temperature rises. The last point is locked to 100% PWM at or below 82°C to preserve the emergency cooling curve.</div>
 <div class="actions"><button class="primary" id="saveCustom">Save custom profile</button><button id="reloadCurve">Discard edits / reload profile</button><button id="resetCurve">Restore selected built-in curve</button><button id="resetAll">Restore all built-in curves</button><button class="danger" id="deleteCustom">Delete selected custom profile</button></div>
 <div class="status" id="editorStatus" role="status" aria-live="polite">Select a profile, then drag its curve points. Your edits are not saved until you press Save custom profile.</div>
</section>
<section class="panel section-gap"><div class="checkrow"><input type="checkbox" id="expertToggle"><label for="expertToggle"><strong>Show expert information</strong></label></div>
 <div id="expertPanel" class="hidden section-gap"><div class="expert-grid">
  <div class="expert-item"><strong>Raw temperatures</strong><span id="rawTemps">—</span></div><div class="expert-item"><strong>Filtered temperatures</strong><span id="filteredTemps">—</span></div><div class="expert-item"><strong>Control temperatures</strong><span id="controlTemps">—</span></div><div class="expert-item"><strong>Requested PWM</strong><span id="requestedPwm">—</span></div><div class="expert-item"><strong>EC registers</strong><span id="ecFlags">—</span></div><div class="expert-item"><strong>Controller health</strong><span id="health">—</span></div>
 </div><p class="small">PWM is a request, not measured fan speed. The CPU/GPU RPM boxes show raw ASUS firmware tachometer telemetry; zero and N/A are not proof that a fan is stopped.</p></div><div class="status alert" id="alert"></div>
</section>
<footer class="footer">Designed for ASUS TUF Gaming FX505DT · BIOS FX505DT.316 · Debian 13. Uses model-specific EC operations. Not a general-purpose laptop fan tool.</footer>
</main>
<script>
'use strict';
const TOKEN='__CSRF_TOKEN__';
const $=id=>document.getElementById(id);
const SVG_NS='http://www.w3.org/2000/svg';
const PLOT={left:58,right:574,top:22,bottom:225,yMin:50,yMax:255,xMax:85};
let profiles=[];let selectedProfile='balanced';let profilesLoaded=false;let latestStatus={};let curveDirty=false;
const curveDraft={cpu:[],gpu:[]};const dragState={cpu:null,gpu:null};const curveColors={cpu:'#73d6a0',gpu:'#85baff'};
const fmt=v=>v===null||v===undefined||!Number.isFinite(Number(v))?'N/A':Number(v).toFixed(1)+'°C';
function setBar(id,v){$(id).style.width=Math.max(0,Math.min(100,Number(v)||0))+'%'}
function cloneCurve(curve){return (curve||[]).map(p=>[Number(p[0]),Number(p[1])])}
function apiCurve(kind){return curveDraft[kind].map(p=>[Number(p[0].toFixed(1)),Math.round(p[1])])}
async function apiPost(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-FX505DT-Token':TOKEN},body:JSON.stringify(body)});let j={};try{j=await r.json()}catch(_e){throw new Error('The controller returned an unreadable response. Check its terminal output.')}if(!r.ok)throw new Error(j.error||('Request failed ('+r.status+')'));return j}
function axisFor(points,liveTemp=null){const first=points.length?points[0][0]:40;const live=Number.isFinite(liveTemp)?liveTemp:first;const minBase=Math.min(first-5,live-5);const maxBase=Math.max(PLOT.xMax,live+5);const min=Math.max(15,Math.floor(minBase/5)*5);const max=Math.min(115,Math.ceil(maxBase/5)*5);return {min,max:Math.max(min+20,max)}}
function sx(temp,axis){return PLOT.left+((temp-axis.min)/(axis.max-axis.min))*(PLOT.right-PLOT.left)}
function sy(pwm){return PLOT.bottom-((pwm-PLOT.yMin)/(PLOT.yMax-PLOT.yMin))*(PLOT.bottom-PLOT.top)}
function makeSvg(tag,attrs={},text=null){const n=document.createElementNS(SVG_NS,tag);for(const [k,v] of Object.entries(attrs))n.setAttribute(k,String(v));if(text!==null)n.textContent=text;return n}
function curvePwm(temp,points){if(!points.length)return null;if(temp<=points[0][0])return points[0][1];if(temp>=points[points.length-1][0])return points[points.length-1][1];for(let i=0;i<points.length-1;i++){const [t0,p0]=points[i],[t1,p1]=points[i+1];if(temp<=t1){const ratio=(temp-t0)/(t1-t0);return Math.round(p0+ratio*(p1-p0))}}return points[points.length-1][1]}
function setDirty(value){curveDirty=value;$('curveDirtyTag').textContent=value?'Unsaved edits':'Saved curve';$('curveDirtyTag').classList.toggle('dirty',value);$('saveCustom').textContent=selectedProfile.startsWith('custom:')?(value?'Save changes to profile':'Update custom profile'):'Save as custom profile'}
function liveValues(kind){const control=latestStatus.control_temperatures||{};const temp=kind==='cpu'?control.cpu_fan:control.gpu_fan;const actual=latestStatus.pwm||{};const command=kind==='cpu'?actual.cpu:actual.gpu;const numeric=v=>v!==null&&v!==undefined&&v!==''&&Number.isFinite(Number(v));return {temp:numeric(temp)?Number(temp):null,command:numeric(command)?Number(command):null}}
function redrawCurve(kind){
 const live=liveValues(kind),svg=$(kind+'Graph'),points=curveDraft[kind],color=curveColors[kind],axis=axisFor(points,live.temp);svg.replaceChildren();
 for(const pwm of [50,100,150,200,255]){const y=sy(pwm);svg.append(makeSvg('line',{x1:PLOT.left,y1:y,x2:PLOT.right,y2:y,class:'curve-grid'}));svg.append(makeSvg('text',{x:5,y:y+4},Math.round(pwm/255*100)+'%'))}
 const step=10;let firstTick=Math.ceil(axis.min/step)*step;for(let temp=firstTick;temp<=PLOT.xMax;temp+=step){const x=sx(temp,axis);svg.append(makeSvg('line',{x1:x,y1:PLOT.top,x2:x,y2:PLOT.bottom,class:'curve-grid'}));svg.append(makeSvg('text',{x:x-10,y:246},String(temp)))}
 svg.append(makeSvg('text',{x:315,y:270,'text-anchor':'middle'},'Temperature (°C)'));
 if(points.length){let d='M'+sx(axis.min,axis)+','+sy(points[0][1]);for(const p of points)d+=' L'+sx(p[0],axis)+','+sy(p[1]);d+=' L'+sx(axis.max,axis)+','+sy(points[points.length-1][1]);svg.append(makeSvg('path',{d,class:'curve-line',stroke:color}));}
 points.forEach((p,i)=>{const circle=makeSvg('circle',{cx:sx(p[0],axis),cy:sy(p[1]),r:8,fill:color,class:'curve-point','data-index':i,tabindex:0,role:'slider','aria-label':kind.toUpperCase()+' curve point '+(i+1),'aria-valuetext':p[0].toFixed(1)+' degrees Celsius, '+Math.round(p[1])+' PWM'});svg.append(circle)});
 if(live.temp!==null){const markerTemp=Math.max(axis.min,Math.min(axis.max,live.temp));const target=curvePwm(live.temp,points);const x=sx(markerTemp,axis),y=sy(target);svg.append(makeSvg('line',{x1:x,y1:PLOT.top,x2:x,y2:PLOT.bottom,class:'live-line'}));svg.append(makeSvg('circle',{cx:x,cy:y,r:7,fill:'#fff',class:'live-dot'}));svg.append(makeSvg('text',{x:Math.min(PLOT.right-8,Math.max(PLOT.left+8,x)),y:PLOT.top+13,'text-anchor':x>PLOT.right-100?'end':'start',class:'live-label'},'LIVE'));const state=latestStatus.profile===selectedProfile&&!curveDirty?'active curve':'preview curve';$(kind+'Live').textContent='Live control input: '+live.temp.toFixed(1)+'°C → '+target+' PWM ('+(target/255*100).toFixed(0)+'%) · '+state+' · current command: '+(live.command===null?'N/A':live.command+'/255');}
 else{$(kind+'Live').textContent='Live input: waiting for controller temperature data…'}
}
function redrawBoth(){redrawCurve('cpu');redrawCurve('gpu')}
function profileLabel(id){return profiles.find(p=>p.id===id)?.label||id}
function showEditor(profileId){const p=profiles.find(x=>x.id===profileId);if(!p)return;selectedProfile=profileId;curveDraft.cpu=cloneCurve(p.curves.cpu);curveDraft.gpu=cloneCurve(p.curves.gpu);$('profileSelect').value=profileId;$('customLabel').value=p.builtin?p.label+' Custom':p.label;$('deleteCustom').disabled=!!p.builtin;$('resetCurve').disabled=!p.builtin;$('saveHelp').textContent=p.builtin?'Saving creates a new custom profile based on this curve.':'Saving updates this selected custom profile.';setDirty(false);redrawBoth();$('editorStatus').textContent='Loaded '+p.label+'. Drag points to edit; changes are only saved when you press Save.';$('editorStatus').className='status'}
async function loadProfiles(){const r=await fetch('/api/profiles');if(!r.ok)throw new Error('Could not load saved profiles');const j=await r.json();profiles=j.profiles||[];const select=$('profileSelect');select.replaceChildren();const defaultProfile=profiles.find(p=>p.id===(j.default_profile||'balanced'));if(defaultProfile){const opt=document.createElement('option');opt.value=defaultProfile.id;opt.textContent='Default · '+defaultProfile.label;select.append(opt)}const built=document.createElement('optgroup');built.label='Built-in profiles';for(const p of profiles.filter(p=>p.builtin&&p.id!==(j.default_profile||'balanced'))){const opt=document.createElement('option');opt.value=p.id;opt.textContent=p.label;built.append(opt)}if(built.children.length)select.append(built);const custom=document.createElement('optgroup');custom.label='Your saved profiles';for(const p of profiles.filter(p=>!p.builtin)){const opt=document.createElement('option');opt.value=p.id;opt.textContent=p.label;custom.append(opt)}if(custom.children.length)select.append(custom);if(!profilesLoaded){selectedProfile=j.active||j.default_profile||'balanced';profilesLoaded=true}if(!profiles.some(p=>p.id===selectedProfile))selectedProfile=j.active||j.default_profile||'balanced';showEditor(selectedProfile)}
async function setProfile(p){if(curveDirty&&!window.confirm('Discard your unsaved curve edits and switch profiles?')){$('profileSelect').value=selectedProfile;return}try{await apiPost('/api/profile',{profile:p});await loadProfiles();selectedProfile=p;showEditor(p);$('editorStatus').textContent='Saved and activated '+profileLabel(p)+'.';$('editorStatus').className='status success';await refresh()}catch(e){$('profileSelect').value=selectedProfile;$('editorStatus').textContent='Could not change profile: '+e.message;$('editorStatus').className='status error'}}
function slugFromName(value){let slug=value.normalize('NFKD').replace(/[\u0300-\u036f]/g,'').toLowerCase().replace(/[^a-z0-9]+/g,'-').replace(/^-+|-+$/g,'').slice(0,32).replace(/-+$/g,'');return slug||'custom-profile'}
function newCustomId(label){if(selectedProfile.startsWith('custom:'))return selectedProfile.slice(7);const base=slugFromName(label);let candidate=base,n=2;const used=new Set(profiles.filter(p=>!p.builtin).map(p=>p.id.slice(7)));while(used.has(candidate)){candidate=(base.slice(0,Math.max(1,29-String(n).length))+'-'+n);n++}return candidate}
async function saveCustom(){const button=$('saveCustom');button.disabled=true;try{const label=$('customLabel').value.trim();if(!label)throw new Error('Enter a name for this profile first.');if(label.length>40)throw new Error('Profile names must be 40 characters or fewer.');const id=newCustomId(label);const result=await apiPost('/api/custom-profile',{id,label,cpu:apiCurve('cpu'),gpu:apiCurve('gpu')});await loadProfiles();selectedProfile=result.profile;showEditor(selectedProfile);$('editorStatus').textContent='Saved and activated “'+label+'”. It will be available after reboot.';$('editorStatus').className='status success';await refresh()}catch(e){$('editorStatus').textContent='Profile was not saved: '+e.message;$('editorStatus').className='status error'}finally{button.disabled=false}}
async function deleteCustom(){try{if(!selectedProfile.startsWith('custom:'))throw new Error('Choose a saved custom profile first.');if(!window.confirm('Delete '+profileLabel(selectedProfile)+'? This cannot be undone.'))return;await apiPost('/api/delete-profile',{id:selectedProfile.slice(7)});selectedProfile='balanced';await loadProfiles();$('editorStatus').textContent='Custom profile deleted. Default · Balanced is selected.';$('editorStatus').className='status success';await refresh()}catch(e){$('editorStatus').textContent=e.message;$('editorStatus').className='status error'}}
async function resetCurve(all=false){try{const target=all?'all':(selectedProfile.startsWith('custom:')?'balanced':selectedProfile);if(!window.confirm(all?'Restore every built-in curve to its factory values?':'Restore the selected built-in curve to its factory values?'))return;await apiPost('/api/reset-curves',{profile:target});if(all||selectedProfile.startsWith('custom:'))selectedProfile='balanced';await loadProfiles();$('editorStatus').textContent=all?'All built-in curves restored.':target+' curve restored to its factory values.';$('editorStatus').className='status success';await refresh()}catch(e){$('editorStatus').textContent='Could not reset curve: '+e.message;$('editorStatus').className='status error'}}
function svgCoordinates(svg,event){const rect=svg.getBoundingClientRect();return {x:(event.clientX-rect.left)/rect.width*600,y:(event.clientY-rect.top)/rect.height*285}}
function movePoint(kind,index,position){const pts=curveDraft[kind];if(!pts[index])return;const prev=pts[index-1],next=pts[index+1],axis=axisFor(pts,liveValues(kind).temp);let temp=axis.min+((position.x-PLOT.left)/(PLOT.right-PLOT.left))*(axis.max-axis.min);let pwm=PLOT.yMax-((position.y-PLOT.top)/(PLOT.bottom-PLOT.top))*(PLOT.yMax-PLOT.yMin);const minTemp=prev?prev[0]+0.5:Math.max(-10,axis.min);const maxTemp=next?next[0]-0.5:82;temp=Math.max(minTemp,Math.min(maxTemp,temp));const minPwm=prev?prev[1]:50,maxPwm=next?next[1]:255;pwm=index===pts.length-1?255:Math.max(minPwm,Math.min(maxPwm,pwm));pts[index]=[Math.round(temp*10)/10,Math.round(pwm)];setDirty(true);redrawCurve(kind)}
function attachCurveInteractions(kind){const svg=$(kind+'Graph');svg.addEventListener('pointerdown',event=>{const target=event.target.closest('[data-index]');if(!target)return;dragState[kind]=Number(target.getAttribute('data-index'));svg.setPointerCapture(event.pointerId);event.preventDefault()});svg.addEventListener('pointermove',event=>{if(dragState[kind]===null)return;movePoint(kind,dragState[kind],svgCoordinates(svg,event))});const finish=()=>{dragState[kind]=null};svg.addEventListener('pointerup',finish);svg.addEventListener('pointercancel',finish);svg.addEventListener('lostpointercapture',finish);svg.addEventListener('keydown',event=>{const target=event.target.closest('[data-index]');if(!target)return;const index=Number(target.getAttribute('data-index')),point=curveDraft[kind][index];if(!point)return;let temp=point[0],pwm=point[1];if(event.key==='ArrowLeft')temp-=1;else if(event.key==='ArrowRight')temp+=1;else if(event.key==='ArrowUp')pwm+=2;else if(event.key==='ArrowDown')pwm-=2;else return;event.preventDefault();const axis=axisFor(curveDraft[kind],liveValues(kind).temp);movePoint(kind,index,{x:sx(temp,axis),y:sy(pwm)});const focusable=svg.querySelector('[data-index="'+index+'"]');if(focusable)focusable.focus()})}
function draw(rows){const c=$('chart'),ctx=c.getContext('2d'),w=c.width,h=c.height;ctx.clearRect(0,0,w,h);ctx.strokeStyle='#2d3b4e';ctx.fillStyle='#9aabba';ctx.font='12px system-ui';for(let t=0;t<=100;t+=20){let y=h-28-(t/100)*(h-48);ctx.beginPath();ctx.moveTo(42,y);ctx.lineTo(w-10,y);ctx.stroke();ctx.fillText(t+'°',5,y+4)}const series=[['cpu_c','#73d6a0'],['nvidia_c','#85baff'],['nvme_c','#f2c56b']];for(const [key,color] of series){ctx.strokeStyle=color;ctx.lineWidth=2;ctx.beginPath();let started=false;rows.forEach((r,i)=>{const raw=r[key];if(raw===null||raw===undefined||raw==='')return;const v=Number(raw);if(!Number.isFinite(v))return;const x=42+(i/Math.max(1,rows.length-1))*(w-55),y=h-28-(Math.min(100,Math.max(0,v))/100)*(h-48);if(!started){ctx.moveTo(x,y);started=true}else ctx.lineTo(x,y)});ctx.stroke()}}
function friendlyNotice(s){const mode=s.mode||'unknown';if(mode==='ec-failsafe')return 'The BIOS/embedded controller is temporarily retaining fan control. The controller is still running and monitoring temperatures; adaptive curve commands are paused while it retries recovery. This is a firmware-control condition, not a controller crash. Keep vents clear and continue watching temperatures.';if(mode==='sensor-failsafe')return 'A required temperature sensor is unavailable. Adaptive control is paused while the controller monitors and retries sensor recovery. Keep the workload light until normal sensor readings return.';if(mode==='emergency')return 'Temperature protection is active. The controller has requested maximum cooling. Reduce the workload and allow temperatures to fall.';if(mode==='emergency-recovery')return 'Temperatures have fallen below the emergency release thresholds. Cooling is being reduced gradually rather than dropping immediately.';return ''}
async function refresh(){try{const [sr,hr]=await Promise.all([fetch('/api/status'),fetch('/api/history?limit=180')]);if(!sr.ok||!hr.ok)throw new Error('HTTP '+(!sr.ok?sr.status:hr.status));const s=await sr.json(),h=await hr.json();latestStatus=s;$('mode').textContent=(s.mode||'unknown').toUpperCase();$('cpu').textContent=fmt(s.temperatures?.cpu);$('gpu').textContent=fmt(s.temperatures?.nvidia);$('nvme').textContent=fmt(s.temperatures?.nvme);$('cpuLoad').textContent='CPU load '+(s.load?.cpu===null?'N/A':(s.load?.cpu??'N/A')+'%');$('gpuLoad').textContent='GPU load '+(s.load?.nvidia===null?'N/A':(s.load?.nvidia??'N/A')+'%');$('rpm').textContent=(s.fans?.cpu_rpm??'N/A')+' / '+(s.fans?.gpu_rpm??'N/A');const cpuPwm=s.pwm?.cpu,gpuPwm=s.pwm?.gpu;$('cpuPwm').textContent=cpuPwm===null||cpuPwm===undefined?'Not commanding':cpuPwm+' / 255';$('gpuPwm').textContent=gpuPwm===null||gpuPwm===undefined?'Not commanding':gpuPwm+' / 255';$('cpuPwmLarge').textContent=cpuPwm===null||cpuPwm===undefined?'—':(cpuPwm/255*100).toFixed(1)+'%';$('gpuPwmLarge').textContent=gpuPwm===null||gpuPwm===undefined?'—':(gpuPwm/255*100).toFixed(1)+'%';setBar('cpuBar',(cpuPwm||0)*100/255);setBar('gpuBar',(gpuPwm||0)*100/255);$('profileInfo').textContent='Active: '+(s.profile_label||s.profile||'—')+' · '+(s.profile_description||'');$('health').textContent='State: '+(s.mode||'unknown')+' · Updated: '+(s.updated_at||'—');const notice=friendlyNotice(s);$('stateNotice').textContent=notice;$('stateNotice').classList.toggle('hidden',!notice);$('alert').textContent=notice||s.alert||'';$('rawTemps').textContent='CPU '+fmt(s.temperatures?.cpu)+' · NVIDIA '+fmt(s.temperatures?.nvidia)+' · NVMe '+fmt(s.temperatures?.nvme);$('filteredTemps').textContent='CPU '+fmt(s.filtered?.cpu)+' · NVIDIA '+fmt(s.filtered?.nvidia);$('controlTemps').textContent='CPU fan '+fmt(s.control_temperatures?.cpu_fan)+' · GPU fan '+fmt(s.control_temperatures?.gpu_fan);$('requestedPwm').textContent='CPU '+(cpuPwm??'N/A')+'/255 · GPU '+(gpuPwm??'N/A')+'/255';$('ecFlags').textContent=s.ec_flags||'Unavailable';draw(h.rows||[]);redrawBoth()}catch(e){$('alert').textContent='Dashboard cannot read controller status: '+e.message}}
$('profileSelect').addEventListener('change',e=>setProfile(e.target.value));$('saveCustom').addEventListener('click',saveCustom);$('reloadCurve').addEventListener('click',()=>{if(curveDirty&&!window.confirm('Discard your unsaved edits?'))return;showEditor(selectedProfile)});$('deleteCustom').addEventListener('click',deleteCustom);$('resetCurve').addEventListener('click',()=>resetCurve(false));$('resetAll').addEventListener('click',()=>resetCurve(true));$('expertToggle').addEventListener('change',e=>$('expertPanel').classList.toggle('hidden',!e.target.checked));attachCurveInteractions('cpu');attachCurveInteractions('gpu');loadProfiles().then(refresh).catch(e=>{$('editorStatus').textContent='Could not initialise dashboard: '+e.message;$('editorStatus').className='status error'});setInterval(refresh,2500);
</script></body></html>
'''


def profile_catalog(config: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for profile_name in PROFILES:
        meta = profile_metadata(config, profile_name)
        entries.append({"id": profile_name, "label": meta["label"],
                        "description": meta["description"], "builtin": True,
                        "curves": config["curves"][profile_name]})
    for custom_id, custom in sorted(config.get("custom_profiles", {}).items()):
        entries.append({"id": f"custom:{custom_id}", "label": custom["label"],
                        "description": "User-defined CPU and GPU curves.", "builtin": False,
                        "curves": {"cpu": custom["cpu"], "gpu": custom["gpu"]}})
    return entries


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    server_version = f"FX505DTDashboard/{VERSION}"
    def log_message(self, fmt: str, *args: Any) -> None:
        # The dashboard polls status/history every 2.5 seconds. These successful
        # reads are noise even in --verbose mode; retain diagnostics for errors
        # and mutating requests such as profile saves.
        status = str(args[-1]) if args else ""
        routine = self.path.startswith(("/api/status", "/api/history", "/api/profiles", "/?")) or self.path == "/"
        if routine and status.startswith("200"):
            return
        LOG.debug("dashboard: " + fmt, *args)

    def _send(self, code: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            LOG.debug("Dashboard client disconnected before response completed")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            page = DASHBOARD_HTML.replace("__CSRF_TOKEN__", self.server.csrf_token).replace("__VERSION__", VERSION)
            self._send(200, page.encode(), "text/html; charset=utf-8")
        elif parsed.path == "/api/status":
            with self.server.snapshot.lock:
                data = dict(self.server.snapshot.data)
            if not data:
                data = _read_status_file()
            else:
                data = mark_status_stale(data)
            self._send(200, json.dumps(data).encode())
        elif parsed.path == "/api/profiles":
            try:
                cfg = load_config()
                self._send(200, json.dumps({"profiles": profile_catalog(cfg), "active": cfg["profile"],
                                            "default_profile": "balanced"}).encode())
            except Exception as exc:
                self._send(500, json.dumps({"error": str(exc)}).encode())
        elif parsed.path == "/api/history":
            limit = 300
            try:
                from urllib.parse import parse_qs
                q = parse_qs(parsed.query)
                limit = int(q.get("limit", ["300"])[0])
            except (ValueError, TypeError):
                pass
            self._send(200, json.dumps({"rows": read_history(limit)}).encode())
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/api/profile", "/api/custom-profile", "/api/delete-profile", "/api/reset-curves"):
            self._send(404, b'{"error":"not found"}')
            return
        expected_origin = f"http://127.0.0.1:{self.server.server_port}"
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        allowed_hosts = (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")
        if origin != expected_origin or host not in allowed_hosts:
            self._send(403, b'{"error":"origin rejected"}')
            return
        supplied = self.headers.get("X-FX505DT-Token", "")
        if not secrets.compare_digest(supplied, self.server.csrf_token):
            self._send(403, b'{"error":"invalid dashboard token"}')
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 16384:
                raise ValueError("invalid request size")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("request body must be a JSON object")
            if path == "/api/profile":
                profile = body.get("profile")
                set_persistent_profile(profile)
                result = {"ok": True, "profile": profile}
            elif path == "/api/custom-profile":
                profile = save_custom_profile(body.get("id", ""), body.get("label", ""),
                                              body.get("cpu"), body.get("gpu"))
                result = {"ok": True, "profile": profile}
            elif path == "/api/delete-profile":
                delete_custom_profile(str(body.get("id", "")))
                result = {"ok": True}
            else:
                reset_builtin_curves(str(body.get("profile", "all")))
                result = {"ok": True}
        except Exception as exc:
            if path == "/api/custom-profile":
                LOG.warning("Custom profile was not saved: %s", exc)
            self._send(400, json.dumps({"error": str(exc)}).encode())
            return
        self._send(200, json.dumps(result).encode())


class DashboardServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    def __init__(self, port: int, snapshot: RuntimeSnapshot):
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.snapshot = snapshot
        self.csrf_token = secrets.token_urlsafe(32)


def start_dashboard(config: dict[str, Any], snapshot: RuntimeSnapshot) -> tuple[Optional[DashboardServer], Optional[threading.Thread]]:
    if not config.get("dashboard", True):
        return None, None
    port = int(config.get("dashboard_port", DEFAULT_DASHBOARD_PORT))
    global DASHBOARD_HTML
    server: Optional[DashboardServer] = None
    try:
        if DASHBOARD_FILE.exists():
            DASHBOARD_HTML = DASHBOARD_FILE.read_text(encoding="utf-8")
        server = DashboardServer(port, snapshot)
        thread = threading.Thread(target=server.serve_forever, name="fx505dt-dashboard", daemon=True)
        thread.start()
    except (OSError, RuntimeError) as exc:
        if server is not None:
            try:
                server.server_close()
            except OSError:
                pass
        LOG.warning("Dashboard unavailable on 127.0.0.1:%d: %s. Fan control will continue without the dashboard.", port, exc)
        return None, None
    LOG.info("Local dashboard: http://127.0.0.1:%d/", port)
    return server, thread


def _read_profile_config() -> dict[str, Any]:
    return load_config()


def _status_payload(profile: str, mode: str, temps: Temps, cpu_filtered: float, gpu_filtered: float,
                    cpu_control: float, gpu_control: float, cpu_pwm: Optional[int], gpu_pwm: Optional[int],
                    alert: str, hw: dict[str, Optional[int]], ec_flags: Optional[tuple[int, int]],
                    profile_override: bool, config: dict[str, Any]) -> dict[str, Any]:
    metadata = profile_metadata(config, profile)
    return {
        "version": VERSION,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "updated_epoch": time.time(),
        "profile": profile,
        "profile_label": metadata["label"],
        "profile_description": metadata["description"],
        "profile_override": profile_override,
        "mode": mode,
        "temperatures": {"cpu": round(temps.cpu, 1), "amd_edge": temps.apu_edge,
                         "nvidia": round(temps.gpu, 1), "nvme": temps.nvme},
        "filtered": {"cpu": round(cpu_filtered, 1), "nvidia": round(gpu_filtered, 1)},
        "control_temperatures": {"cpu_fan": round(cpu_control, 1), "gpu_fan": round(gpu_control, 1)},
        "pwm": {"cpu": cpu_pwm, "gpu": gpu_pwm},
        "fans": {"cpu_rpm": hw["cpu_fan_rpm"], "gpu_rpm": hw["gpu_fan_rpm"]},
        "hwmon": hw,
        "load": {"cpu": None if temps.cpu_load is None else round(temps.cpu_load, 1),
                 "nvidia": temps.nvidia_util, "nvidia_power_w": temps.nvidia_power},
        "ec_flags": (f"CPU {ec_flags[0]:#04x} / GPU {ec_flags[1]:#04x}" if ec_flags else "not available"),
        "alert": alert,
    }


def _history_row(profile: str, mode: str, temps: Temps, cpu_control: float, gpu_control: float,
                 cpu_pwm: Optional[int], gpu_pwm: Optional[int], hw: dict[str, Optional[int]], alert: str) -> dict[str, Any]:
    return {
        "timestamp": time.time(), "profile": profile, "mode": mode,
        "cpu_c": round(temps.cpu, 2), "amd_edge_c": temps.apu_edge,
        "nvidia_c": round(temps.gpu, 2), "nvme_c": temps.nvme,
        "cpu_control_c": round(cpu_control, 2), "gpu_control_c": round(gpu_control, 2),
        "cpu_pwm": cpu_pwm, "gpu_pwm": gpu_pwm,
        "cpu_rpm": hw["cpu_fan_rpm"], "gpu_rpm": hw["gpu_fan_rpm"],
        "cpu_load_percent": temps.cpu_load, "nvidia_util_percent": temps.nvidia_util,
        "nvidia_power_w": temps.nvidia_power, "alert": alert,
    }


def _log_profile_change(old: str, new: str) -> None:
    LOG.warning("Cooling profile changed: %s -> %s", old, new)


def _sensor_failsafe_payload(profile: str, config: dict[str, Any], alert: str,
                             pwm_cpu: Optional[int], pwm_gpu: Optional[int]) -> dict[str, Any]:
    """Publish an explicit failsafe state without presenting stale temperatures as live."""
    hw = _read_asus_hwmon()
    metadata = profile_metadata(config, profile)
    try:
        flags = read_ec_flags()
        flag_text = f"CPU {flags[0]:#04x} / GPU {flags[1]:#04x}"
    except Exception:
        flag_text = "not available"
    return {
        "version": VERSION,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "updated_epoch": time.time(),
        "profile": profile,
        "profile_label": metadata["label"],
        "profile_description": metadata["description"],
        "profile_override": False,
        "mode": "sensor-failsafe",
        "temperatures": {"cpu": None, "amd_edge": None, "nvidia": None, "nvme": None},
        "filtered": {"cpu": None, "nvidia": None},
        "control_temperatures": {"cpu_fan": None, "gpu_fan": None},
        "pwm": {"cpu": pwm_cpu, "gpu": pwm_gpu},
        "fans": {"cpu_rpm": hw["cpu_fan_rpm"], "gpu_rpm": hw["gpu_fan_rpm"]},
        "hwmon": hw,
        "load": {"cpu": None, "nvidia": None, "nvidia_power_w": None},
        "ec_flags": flag_text,
        "alert": alert,
    }


def run_controller(dry_run: bool, sample_limit: Optional[int], profile_override: Optional[str],
                   no_dashboard: bool = False) -> int:
    global _running, _resume_requested
    _running = True
    _resume_requested = False
    if not dry_run and os.geteuid() != 0:
        LOG.error("Run live fan control as root.")
        return 2

    lock_fd: Optional[int] = None
    ownership_marked = False
    if not dry_run:
        try:
            lock_fd = acquire_instance_lock()
        except RuntimeError as exc:
            LOG.error("%s", exc)
            return 2

    server: Optional[DashboardServer] = None
    snapshot: Optional[RuntimeSnapshot] = None
    history: Optional[HistoryWriter] = None
    try:
        check_model()
        print_startup_banner(profile_override, dry_run)
        startup_ec_fault = False
        if not dry_run:
            LOG.info("Fan RPM values are best-effort ASUS firmware telemetry: 0 or N/A can appear while a fan is physically spinning. They are not a reliable fan-stall indicator; verify airflow and monitor temperatures.")
            check_live_compatibility()
            require_exclusive_fan_control()
            # Mark ownership before the first EC operation so systemd can run
            # recovery if this process is killed during initialization.
            mark_control_ownership()
            ownership_marked = True
            # Establish a safe firmware/EC state before parsing user-editable
            # config. A malformed config must never leave a previous low-PWM
            # session active without an attempted safety hand-off.
            startup_ec_fault = not restore_firmware_auto()
            if startup_ec_fault:
                if LOG_VERBOSITY == 0:
                    LOG.info("The firmware fan-control state is not verified yet. The controller will stay running, monitor temperatures and retry recovery automatically; your selected curves are paused. This may take a little while, so please leave it running.")
                else:
                    LOG.warning("The BIOS/embedded controller is temporarily retaining fan control. The controller will stay running, keep monitoring temperatures and retry recovery; adaptive fan requests remain paused until stable EC verification succeeds.")
            elif LOG_VERBOSITY == 0:
                LOG.info("Firmware checks passed. Checking temperatures before enabling your selected fan curves.")

        config = _read_profile_config()
        active_profile = profile_override or config["profile"]
        if not profile_exists(config, active_profile):
            raise RuntimeError(f"unknown profile: {active_profile!r}")
        curves = _profile_curves(config, active_profile)

        initial: list[Temps] = []
        initial_sensor_errors = 0
        for index in range(3):
            try:
                initial.append(read_temperatures())
            except Exception as exc:
                initial_sensor_errors += 1
                LOG.error("Initial temperature read %d/3 failed: %s", index + 1, exc)
                if not dry_run:
                    ensure_safety_cooling("initial temperature sensors unavailable")
            if index < 2:
                time.sleep(1.0)

        if not initial:
            if dry_run:
                raise RuntimeError("no valid initial CPU/NVIDIA temperature sample; dry run cannot calculate a safe request")
            LOG.critical("No valid initial CPU/NVIDIA temperature sample. Keeping the controller alive in sensor-failsafe and retrying readings; adaptive low PWM is prohibited.")
            ensure_safety_cooling("no valid initial CPU/NVIDIA temperature sample")
            # Do not terminate here: exiting would run cleanup and could hand a
            # sensor-blind system back to the quiet firmware profile. The main
            # loop below keeps the maximum-cooling failsafe active and retries.

        sensor_fault_active = (initial_sensor_errors > 0) and not dry_run
        sensor_recovery_samples = 0
        if sensor_fault_active:
            LOG.error("One or more startup sensor reads failed. Staying in maximum-cooling sensor failsafe until three consecutive complete readings succeed.")
            ensure_safety_cooling("incomplete startup sensor validation")
        else:
            LOG.info("Sensors OK: CPU/APU %.1f C, NVIDIA %.1f C, NVMe %s; profile=%s",
                     initial[-1].cpu, initial[-1].gpu,
                     format_optional_temperature(initial[-1].nvme), active_profile)

        snapshot = RuntimeSnapshot({}, threading.Lock())
        if not dry_run and not no_dashboard:
            try:
                server, _thread = start_dashboard(config, snapshot)
            except Exception as exc:
                # A browser/dashboard problem must never prevent the cooling loop.
                LOG.exception("Dashboard startup failed; continuing without the dashboard: %s", exc)
                server = None
        if not dry_run:
            initial_service_status = ("ASUS firmware retains fan control; monitoring and retrying EC recovery"
                                      if startup_ec_fault else "Validating temperatures before fan curves become active")
            notify_systemd("READY=1\nSTATUS=" + initial_service_status)

        cpu_filter, gpu_filter, nvme_filter = TemperatureFilter(), TemperatureFilter(), TemperatureFilter()
        cpu_filter.value = (sum(x.cpu for x in initial) / len(initial)) if initial else None
        gpu_filter.value = (sum(x.gpu for x in initial) / len(initial)) if initial else None
        nvme_initial = [x.nvme for x in initial if x.nvme is not None]
        if nvme_initial:
            nvme_filter.value = sum(nvme_initial) / len(nvme_initial)

        cpu_pwm: Optional[int] = None if not dry_run else MIN_PWM
        gpu_pwm: Optional[int] = None if not dry_run else MIN_PWM
        emergency = EmergencyLatch()
        last_log = 0.0
        last_friendly_status = time.monotonic()
        last_ec_check = time.monotonic()
        last_ec_failsafe_request = 0.0
        ec_fault_active = startup_ec_fault
        ec_failsafe_request_ok = False
        ec_full_on_confirmed = (read_ec_forced_full_state() is True) if startup_ec_fault and not dry_run else False
        last_sensor_failsafe_request = 0.0
        last_config_check = 0.0
        previous_boot_offset = boot_suspend_offset()
        completed = 0
        startup_curve_confirmed = False
        alert = ""
        alert_active = False

        if not dry_run:
            try:
                history = HistoryWriter()
            except OSError as exc:
                LOG.warning("Telemetry history is unavailable; fan control will continue without CSV history: %s", exc)
                history = None

        while _running and (sample_limit is None or completed < sample_limit):
            now = time.monotonic()
            current_boot_offset = boot_suspend_offset()
            resumed = _resume_requested
            _resume_requested = False
            if current_boot_offset is not None and previous_boot_offset is not None:
                if current_boot_offset - previous_boot_offset > RESUME_OFFSET_THRESHOLD_SECONDS:
                    resumed = True
            previous_boot_offset = current_boot_offset

            if resumed and not dry_run:
                if LOG_VERBOSITY == 0:
                    LOG.info("Wake from sleep detected. Checking BIOS/EC stability before fan curves resume.")
                else:
                    LOG.warning("Resume detected; reinitialising firmware fan control before adaptive writes.")
                if not restore_firmware_auto():
                    ec_fault_active = True
                    ec_failsafe_request_ok = False
                    alert = "EC recovery after resume failed; maximum cooling requested"
                    if LOG_VERBOSITY == 0:
                        LOG.info("The firmware is still retaining fan control after wake. Temperature monitoring continues and the controller will retry automatically.")
                    else:
                        log_ec_recovery_detail(logging.CRITICAL,
                            "Resume recovery was not verified; staying in EC failsafe and retrying.")
                else:
                    ec_fault_active = False
                    ec_failsafe_request_ok = False
                    ec_full_on_confirmed = False
                    cpu_pwm = gpu_pwm = None
                    cpu_filter.value = gpu_filter.value = nvme_filter.value = None

            # Invalid edits never replace the last known-good curve. The user can
            # repair the file or use the dashboard without losing cooling control.
            if not dry_run and now - last_config_check >= 5.0 and profile_override is None:
                try:
                    new_cfg = _read_profile_config()
                    new_profile = new_cfg["profile"]
                    if not profile_exists(new_cfg, new_profile):
                        raise ValueError(f"stored profile {new_profile!r} no longer exists")
                    if new_cfg != config or new_profile != active_profile:
                        if new_profile != active_profile:
                            _log_profile_change(active_profile, new_profile)
                        active_profile = new_profile
                        curves = _profile_curves(new_cfg, active_profile)
                        config = new_cfg
                        cpu_pwm = gpu_pwm = None
                        alert = ""
                except Exception as exc:
                    LOG.error("Ignoring invalid configuration update; continuing with the last known-good profile: %s", exc)
                    alert = "Configuration change rejected; last known-good profile remains active"
                last_config_check = now

            ec_check_allowed = (not emergency.active and not emergency.recovering and
                                not sensor_fault_active and cpu_pwm != MAX_PWM and gpu_pwm != MAX_PWM)
            ec_interval = EC_FAULT_RETRY_SECONDS if ec_fault_active else EC_CHECK_SECONDS
            if not dry_run and now - last_ec_check >= ec_interval and (ec_check_allowed or ec_fault_active):
                healthy, repaired, ec_error = check_ec_health()
                last_ec_check = time.monotonic()
                if healthy:
                    if repaired or ec_fault_active:
                        if LOG_VERBOSITY == 0:
                            LOG.info("BIOS/EC recovery has succeeded. Rechecking temperatures and preparing your selected fan curves.")
                        else:
                            LOG.warning("EC state is healthy again; resetting controller output state before adaptive control.")
                        cpu_pwm = gpu_pwm = None
                    ec_fault_active = False
                    ec_failsafe_request_ok = False
                    ec_full_on_confirmed = False
                    if alert.startswith("EC fault"):
                        alert = ""
                else:
                    if not ec_fault_active:
                        if LOG_VERBOSITY == 0 and is_expected_ec_flag_state_error(ec_error):
                            LOG.info("ASUS firmware is still reporting its fan-control override. The controller is monitoring temperatures and will retry; selected curves are paused for now.")
                        else:
                            LOG.error("EC health could not be verified: %s. Entering EC failsafe without stopping the controller; temperature monitoring continues and adaptive fan requests remain paused.", ec_error)
                    ec_fault_active = True
                    alert = "EC fault: firmware fan state is not verified; quiet PWM is disabled"
                    if (not ec_failsafe_request_ok or
                            time.monotonic() - last_ec_failsafe_request >= EC_RETRY_SECONDS):
                        ec_failsafe_request_ok, ec_full_on_confirmed = ensure_safety_cooling(
                            "EC state is unreadable or not verified")
                        last_ec_failsafe_request = time.monotonic()
                        if ec_failsafe_request_ok and not ec_full_on_confirmed:
                            cpu_pwm = gpu_pwm = MAX_PWM
                        else:
                            cpu_pwm = gpu_pwm = None
            
            try:
                temps = read_temperatures()
            except Exception as exc:
                if dry_run:
                    raise
                if not sensor_fault_active:
                    LOG.error("Required temperature sensor failed; entering maximum-cooling sensor failsafe: %s", exc)
                sensor_fault_active = True
                sensor_recovery_samples = 0
                alert = "Temperature sensor unavailable; maximum cooling requested"
                if time.monotonic() - last_sensor_failsafe_request >= EC_RETRY_SECONDS:
                    cooling_ok, ec_forced = ensure_safety_cooling("required temperature sensor unavailable")
                    last_sensor_failsafe_request = time.monotonic()
                    ec_full_on_confirmed = ec_forced
                    cpu_pwm = gpu_pwm = (None if ec_forced else MAX_PWM if cooling_ok else None)
                if snapshot is not None:
                    _write_status(snapshot, _sensor_failsafe_payload(active_profile, config, alert, cpu_pwm, gpu_pwm))
                notify_systemd("WATCHDOG=1\nSTATUS=sensor-failsafe")
                if not dry_run:
                    time.sleep(float(config.get("poll_seconds", POLL_SECONDS)))
                continue

            if sensor_fault_active and not dry_run:
                sensor_recovery_samples += 1
                if sensor_recovery_samples < 3:
                    alert = f"Temperature sensors are responding again ({sensor_recovery_samples}/3); keeping maximum cooling until readings are stable"
                    if time.monotonic() - last_sensor_failsafe_request >= EC_RETRY_SECONDS:
                        cooling_ok, ec_forced = ensure_safety_cooling("confirming recovered temperature sensors")
                        last_sensor_failsafe_request = time.monotonic()
                        ec_full_on_confirmed = ec_forced
                        cpu_pwm = gpu_pwm = (None if ec_forced else MAX_PWM if cooling_ok else None)
                    if snapshot is not None:
                        _write_status(snapshot, _sensor_failsafe_payload(active_profile, config, alert, cpu_pwm, gpu_pwm))
                    notify_systemd("WATCHDOG=1\nSTATUS=sensor-failsafe validation")
                    time.sleep(float(config.get("poll_seconds", POLL_SECONDS)))
                    continue
                LOG.warning("Temperature sensors recovered for three consecutive samples; restoring firmware fan state before resuming the selected curve.")
                if restore_firmware_auto():
                    sensor_fault_active = False
                    sensor_recovery_samples = 0
                    ec_fault_active = False
                    ec_failsafe_request_ok = False
                    cpu_pwm = gpu_pwm = None
                    cpu_filter.value = gpu_filter.value = nvme_filter.value = None
                    alert = ""
                else:
                    ec_fault_active = True
                    ec_failsafe_request_ok = False
                    alert = "Temperature readings recovered, but EC recovery is unverified; maximum cooling remains active"
                    cooling_ok, ec_forced = ensure_safety_cooling("EC recovery after sensor outage failed")
                    ec_full_on_confirmed = ec_forced
                    cpu_pwm = gpu_pwm = (None if ec_forced else MAX_PWM if cooling_ok else None)
                    last_ec_check = time.monotonic()
                    notify_systemd("WATCHDOG=1\nSTATUS=EC recovery after sensor outage")
                    time.sleep(float(config.get("poll_seconds", POLL_SECONDS)))
                    continue

            p = profile_metadata(config, active_profile)
            filtered_cpu = cpu_filter.update(temps.cpu, p["rise_alpha"], p["fast_rise_alpha"], p["fast_rise_at"], p["fall_alpha"])
            filtered_gpu = gpu_filter.update(temps.gpu, p["rise_alpha"], p["fast_rise_alpha"], p["fast_rise_at"], p["fall_alpha"])
            filtered_nvme = nvme_filter.update(temps.nvme, p["rise_alpha"], p["fast_rise_alpha"], p["fast_rise_at"], p["fall_alpha"]) if temps.nvme is not None else None
            cpu_control, gpu_control = derive_fan_temperatures(filtered_cpu, filtered_gpu, filtered_nvme)
            emergency_active, emergency_recovery, transition = emergency.update(temps.cpu, temps.gpu, temps.nvme, now)
            if transition:
                if "emergency threshold" in transition:
                    alert = transition
                    LOG.critical("Raw temperature emergency: CPU %.1f C, NVIDIA %.1f C, NVMe %s",
                                 temps.cpu, temps.gpu, format_optional_temperature(temps.nvme))
                else:
                    alert = "Emergency cleared; adaptive recovery started"
                    LOG.warning("%s after %.0f seconds below release thresholds.", transition, RELEASE_DWELL_SECONDS)
            if not emergency_active and not emergency_recovery:
                alert_active = False
                if alert.startswith("emergency") or alert.startswith("Emergency"):
                    alert = ""
            prealarm = (temps.cpu >= 78.0 or temps.gpu >= 76.0 or
                        (temps.nvme is not None and temps.nvme >= 70.0))
            if prealarm and not alert_active and not emergency_active and not ec_fault_active and not sensor_fault_active:
                alert = "High temperature warning; increased cooling requested"
                alert_active = True
                log_high_temperature_warning(alert, temps)
            elif not prealarm and alert_active:
                alert_active = False
                if not ec_fault_active and not sensor_fault_active:
                    alert = ""

            cpu_curve, gpu_curve = curves
            cpu_target = interpolate(cpu_control, cpu_curve)
            gpu_target = interpolate(gpu_control, gpu_curve)
            cpu_rise = rise_limit_for(cpu_control, active_profile)
            gpu_rise = rise_limit_for(gpu_control, active_profile)
            if emergency_active or ec_fault_active or sensor_fault_active:
                next_cpu = next_gpu = MAX_PWM
            elif emergency_recovery:
                next_cpu = slew(cpu_pwm, cpu_target, cpu_rise, EMERGENCY_RECOVERY_FALL_PER_TICK)
                next_gpu = slew(gpu_pwm, gpu_target, gpu_rise, EMERGENCY_RECOVERY_FALL_PER_TICK)
                if next_cpu == cpu_target and next_gpu == gpu_target:
                    emergency.recovering = False
            else:
                next_cpu = slew(cpu_pwm, cpu_target, cpu_rise, p["fall_step"])
                next_gpu = slew(gpu_pwm, gpu_target, gpu_rise, p["fall_step"])

            if not dry_run:
                if ec_fault_active or sensor_fault_active:
                    # No quiet PWM is sent while either EC state or temperature
                    # telemetry is unverified. If BIOS bit 6 is set, firmware
                    # already reports Full On; leave requested PWM unknown rather
                    # than issuing another manual command. Otherwise use the
                    # best-effort explicit maximum request made above.
                    if sensor_fault_active and not ec_full_on_confirmed:
                        if ec_failsafe_request_ok:
                            cpu_pwm = gpu_pwm = MAX_PWM
                    elif ec_fault_active and ec_full_on_confirmed:
                        cpu_pwm = gpu_pwm = None
                    elif ec_failsafe_request_ok:
                        cpu_pwm = gpu_pwm = MAX_PWM
                else:
                    try:
                        if next_cpu != cpu_pwm:
                            set_fan_pwm(1, next_cpu)
                            cpu_pwm = next_cpu
                        if next_gpu != gpu_pwm:
                            set_fan_pwm(2, next_gpu)
                            gpu_pwm = next_gpu
                        if not startup_curve_confirmed and not ec_fault_active and not sensor_fault_active:
                            active_label = profile_metadata(config, active_profile)["label"]
                            LOG.info("BIOS/EC and temperature checks passed. The '%s' CPU/GPU fan curves are now active.",
                                     active_label)
                            startup_curve_confirmed = True
                    except Exception as exc:
                        LOG.error("Fan PWM command failed; switching to maximum-cooling EC failsafe: %s", exc)
                        ec_fault_active = True
                        alert = "Fan-control command failed; maximum cooling requested while EC state is rechecked"
                        cpu_pwm = gpu_pwm = None
                        ec_failsafe_request_ok = request_full_fans("A fan PWM command failed")
                        last_ec_failsafe_request = time.monotonic()
                        last_ec_check = time.monotonic()
                        if ec_failsafe_request_ok:
                            cpu_pwm = gpu_pwm = MAX_PWM
            else:
                cpu_pwm, gpu_pwm = next_cpu, next_gpu

            mode = ("sensor-failsafe" if sensor_fault_active else "ec-failsafe" if ec_fault_active else
                    "emergency" if emergency_active else "emergency-recovery" if emergency.recovering else "adaptive")
            hw = _read_asus_hwmon()
            ec_flags: Optional[tuple[int, int]] = None
            if not dry_run:
                try:
                    ec_flags = read_ec_flags()
                except Exception:
                    ec_flags = None
            snapshot_data = _status_payload(active_profile, mode, temps, filtered_cpu, filtered_gpu,
                                            cpu_control, gpu_control, cpu_pwm, gpu_pwm, alert,
                                            hw, ec_flags, profile_override is not None, config)
            if snapshot is not None:
                _write_status(snapshot, snapshot_data)
            if history is not None:
                history.append(_history_row(active_profile, mode, temps, cpu_control, gpu_control,
                                            cpu_pwm, gpu_pwm, hw, alert))
            completed += 1
            if LOG_VERBOSITY >= 1 or dry_run:
                if now - last_log >= LOG_INTERVAL_SECONDS or emergency_active or dry_run or ec_fault_active or sensor_fault_active:
                    LOG.info("profile=%s mode=%s raw CPU %.1f C / NVIDIA %.1f C / NVMe %s; "
                             "filtered CPU %.1f / GPU %.1f; control CPU %.1f / GPU %.1f C; "
                             "PWM CPU=%s, GPU=%s; RPM CPU=%s / GPU=%s%s",
                             active_profile, mode, temps.cpu, temps.gpu,
                             format_optional_temperature(temps.nvme),
                             filtered_cpu, filtered_gpu, cpu_control, gpu_control,
                             format_pwm(cpu_pwm), format_pwm(gpu_pwm),
                             hw["cpu_fan_rpm"] if hw["cpu_fan_rpm"] is not None else "N/A",
                             hw["gpu_fan_rpm"] if hw["gpu_fan_rpm"] is not None else "N/A",
                             (" EC_FAILSAFE" if ec_fault_active else " SENSOR_FAILSAFE" if sensor_fault_active else " EMERGENCY" if emergency_active else ""))
                    last_log = now
            elif now - last_friendly_status >= (FRIENDLY_EMERGENCY_INTERVAL_SECONDS if emergency_active else FRIENDLY_STATUS_INTERVAL_SECONDS):
                if ec_fault_active:
                    LOG.info("Still monitoring temperatures: CPU %.1f°C, NVIDIA GPU %.1f°C. ASUS firmware currently has fan control; your selected curves remain paused while recovery retries automatically.",
                             temps.cpu, temps.gpu)
                elif sensor_fault_active:
                    LOG.info("Temperature monitoring is still recovering. Safety cooling remains requested and adaptive curves are paused.")
                elif emergency_active:
                    LOG.info("Emergency cooling remains active. Both fan requests are at 100%%; CPU %.1f°C, NVIDIA GPU %.1f°C.",
                             temps.cpu, temps.gpu)
                elif emergency_recovery:
                    LOG.info("Temperatures are below the emergency thresholds. Cooling is easing back toward your selected curves; CPU %.1f°C, NVIDIA GPU %.1f°C.",
                             temps.cpu, temps.gpu)
                else:
                    active_label = profile_metadata(config, active_profile)["label"]
                    LOG.info("Your %s fan curves are active. CPU %.1f°C, NVIDIA GPU %.1f°C.",
                             active_label, temps.cpu, temps.gpu)
                last_friendly_status = now
            if not dry_run:
                if ec_fault_active:
                    service_status = "ASUS firmware retains fan control; monitoring and retrying EC recovery"
                elif sensor_fault_active:
                    service_status = "Temperature sensor failsafe; monitoring and retrying sensor reads"
                elif emergency_active:
                    service_status = "Emergency cooling active"
                else:
                    service_status = mode + " / " + active_profile
                notify_systemd("WATCHDOG=1\nSTATUS=" + service_status)
            if sample_limit is None or completed < sample_limit:
                time.sleep(float(config.get("poll_seconds", POLL_SECONDS)))

    except KeyboardInterrupt:
        LOG.info("Interrupted by user.")
    except Exception as exc:
        LOG.exception("Controller stopped: %s", exc)
        return 1
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        if (
            not dry_run
            and ownership_marked
            and has_control_ownership()
            and not os.environ.get("NOTIFY_SOCKET")
        ):
            # Foreground process owns graceful recovery. Under systemd,
            # ExecStopPost runs --auto-if-owned, including after an unexpected
            # exit. Keep the marker if recovery fails so the next explicit
            # recovery attempt can retry.
            if restore_firmware_auto(settle_window=False):
                clear_control_ownership()

            # Foreground process owns graceful recovery. Under systemd,
            # ExecStopPost runs --auto-if-owned, including after an unexpected
            # exit. Keep the marker if recovery fails so the next explicit
            # recovery attempt can retry.
            if restore_firmware_auto(settle_window=False):
                clear_control_ownership()
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    if dry_run and sample_limit is not None:
        LOG.info("Dry run complete: %d samples; no fan-control writes were made.", completed)
    return 0

def print_status() -> int:
    data = _read_status_file()
    print(f"FX505DT Fan Controller v{VERSION} — status (read-only)")
    print(f"Mode: {data.get('mode', 'unknown')}")
    print(f"Profile: {data.get('profile_label', data.get('profile', 'unknown'))}")
    temps = data.get("temperatures", {})
    print("Temperatures: " + ", ".join(f"{k}={v if v is not None else 'N/A'}" for k, v in temps.items()))
    fans = data.get("fans", {})
    print(f"Fan RPM: CPU={fans.get('cpu_rpm', 'N/A')}, GPU={fans.get('gpu_rpm', 'N/A')}")
    pwm = data.get("pwm", {})
    print(f"Requested PWM: CPU={pwm.get('cpu', 'N/A')}, GPU={pwm.get('gpu', 'N/A')} (0–255)")
    print(f"EC flags: {data.get('ec_flags', 'N/A')}")
    if data.get("updated_at"):
        try:
            age = max(0.0, time.time() - float(data.get("updated_epoch", 0.0)))
            print(f"Last daemon update: {data['updated_at']} ({age:.0f} seconds ago)")
        except (TypeError, ValueError):
            print(f"Last daemon update: {data['updated_at']} (age unavailable)")
    if data.get("alert"):
        print(f"Alert: {data['alert']}")
    print("Note: RPM is best-effort firmware telemetry. A value of 0 or N/A can appear while a fan spins; it is not a fan-health test.")
    print("      Requested PWM is a command, not measured fan speed. Check physical airflow and temperatures during supervised testing.")
    return 0


def print_doctor() -> int:
    use_color = terminal_color_enabled(sys.stdout)
    colors = {
        "title": "\033[1;36m",
        "ok": "\033[1;32m",
        "warn": "\033[1;33m",
        "info": "\033[36m",
        "reset": "\033[0m",
    } if use_color else {key: "" for key in ("title", "ok", "warn", "info", "reset")}

    def tagged(tag: str, message: str) -> str:
        shade = colors["ok"] if tag == "OK" else colors["warn"] if tag == "WARN" else colors["info"]
        return f"{shade}[{tag}]{colors['reset']} {message}"

    print(f"{colors['title']}FX505DT Fan Controller v{VERSION} — read-only diagnostics{colors['reset']}")
    checks: list[tuple[str, bool, str]] = []
    product = _read_text("/sys/class/dmi/id/product_name")
    bios = _read_text("/sys/class/dmi/id/bios_version")
    checks.append(("FX505DT model", MODEL_TOKEN in product.upper(), product))
    checks.append((f"BIOS compatibility ({TESTED_BIOS_VERSION})", bios == TESTED_BIOS_VERSION, bios))
    checks.append(("/proc/acpi/call", ACPI_CALL.exists(), str(ACPI_CALL)))
    try:
        cpu = _read_hwmon_max("k10temp")
        checks.append(("AMD k10temp", cpu is not None, f"{cpu} C"))
    except Exception as exc:
        checks.append(("AMD k10temp", False, str(exc)))
    nvidia = _run_text(["nvidia-smi", "--query-gpu=name,temperature.gpu", "--format=csv,noheader"])
    checks.append(("NVIDIA driver/sensor", nvidia is not None, nvidia or "nvidia-smi unavailable"))
    amd = _read_hwmon_max("amdgpu")
    checks.append(("AMD APU sensor (optional)", amd is not None, f"{amd} C" if amd is not None else "not exposed"))
    nvme = _read_hwmon_max("nvme")
    checks.append(("NVMe sensor (optional)", nvme is not None, f"{nvme} C" if nvme is not None else "not exposed"))
    distro = supported_platform_description()
    distro_values = read_os_release()
    distro_ok = distro_values.get("ID", "").lower() == "debian" and distro_values.get("VERSION_ID") == "13"
    checks.append(("Supported distribution", distro_ok, f"{distro} (Debian 13 required for live writes)"))
    modules = _read_text("/proc/modules")
    checks.append(("asus_nb_wmi module", "asus_nb_wmi" in modules, "loaded" if "asus_nb_wmi" in modules else "not loaded"))
    checks.append(("acpi_call module", "acpi_call" in modules, "loaded" if "acpi_call" in modules else "not loaded"))
    try:
        cfg = load_config()
        checks.append(("Configuration", True, f"profile={cfg['profile']}; port={cfg['dashboard_port']}"))
    except Exception as exc:
        checks.append(("Configuration", False, str(exc)))
    platform_exact = (MODEL_TOKEN in product.upper() and bios == TESTED_BIOS_VERSION and distro_ok)
    if platform_exact and ACPI_CALL.exists():
        try:
            regs_first = read_ec_flags()
            time.sleep(0.25)
            regs_second = read_ec_flags()
            stable = regs_first == regs_second
            ok = stable and _ec_flags_are_clear(regs_second)
            detail = f"CPU={regs_second[0]:#04x}, GPU={regs_second[1]:#04x}"
            if not stable:
                detail += f" (changing: first CPU={regs_first[0]:#04x}, GPU={regs_first[1]:#04x})"
            elif not ok:
                detail += " (forced-full-speed bit 6 is set)"
            detail += "; point-in-time only, flags can reassert"
            checks.append(("EC forced-full-speed flags (point-in-time)", ok, detail))
        except Exception as exc:
            checks.append(("EC read access", False, str(exc)))
    else:
        checks.append(("EC read access", False, "skipped because the exact supported model/BIOS/platform was not confirmed"))
    competing = detect_competing_fan_tools()
    detail = (", ".join(f"{name} PID {pid}" for pid, name in competing)
              if competing else "no known competing fan manager detected")
    checks.append(("Other fan managers (optional)", not competing, detail))
    hw = _read_asus_hwmon()
    for label, ok, detail in checks:
        print(tagged("OK" if ok else "WARN", f"{label}: {detail}"))
    print(tagged("INFO", f"CPU fan tachometer: {describe_fan_rpm_telemetry(hw['cpu_fan_rpm'])}"))
    print(tagged("INFO", f"GPU fan tachometer: {describe_fan_rpm_telemetry(hw['gpu_fan_rpm'])}"))
    print(tagged("INFO", "RPM is not a fan-health test on this platform; check physical airflow at both exhausts."))
    print(tagged("INFO", "No fan-control writes were performed."))
    print(tagged("INFO", "EC flags can reassert asynchronously on this BIOS; live control performs continuous checks."))
    required = [ok for label, ok, _ in checks if "optional" not in label and "CPU fan RPM telemetry" not in label]
    return 0 if all(required) else 1


def print_config() -> int:
    try:
        cfg = load_config()
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(cfg, indent=2))
    return 0


def restore_auto_command(only_if_owned: bool = False) -> int:
    if os.geteuid() != 0:
        LOG.error("--auto requires root")
        return 2
    if only_if_owned and not has_control_ownership():
        LOG.info("No controller ownership marker is present; no EC recovery is needed.")
        return 0
    competing = detect_competing_fan_tools()
    if competing:
        details = ", ".join(f"{name} (PID {pid})" for pid, name in competing)
        action = "Skipping systemd automatic recovery" if only_if_owned else "Refusing manual automatic-mode recovery"
        LOG.error("%s because another fan manager is active: %s. Stop that manager first, then retry 'sudo fx505dt-fanctl --auto'.", action, details)
        return 1
    try:
        lock_fd = acquire_instance_lock()
    except RuntimeError as exc:
        LOG.error("%s Stop the running controller first.", exc)
        return 2
    try:
        ok = restore_firmware_auto()
        if ok:
            clear_control_ownership()
            if LOG_VERBOSITY == 0 and not only_if_owned:
                LOG.info("ASUS automatic Silent cooling is restored and the EC flags passed verification.")
        elif LOG_VERBOSITY == 0 and not only_if_owned:
            LOG.info("ASUS firmware is still retaining fan control. The automatic-mode state could not be verified; keep monitoring temperatures and retry later.")
        return 0 if ok else 1
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def signal_handler(signum: int, _frame: Any) -> None:
    global _running, _resume_requested
    if signum == signal.SIGUSR1:
        _resume_requested = True
    else:
        _running = False


def build_argument_parser() -> argparse.ArgumentParser:
    """Build the public CLI parser; kept separate so option compatibility is testable."""
    parser = argparse.ArgumentParser(description=f"ASUS FX505DT fan controller {VERSION}")
    parser.add_argument("--version", action="version", version=f"FX505DT Fan Controller {VERSION}")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="calculate fan requests without ACPI writes")
    group.add_argument("--status", action="store_true", help="show current controller state")
    group.add_argument("--doctor", action="store_true", help="read-only diagnostics")
    group.add_argument("--auto", action="store_true", help="restore ASUS firmware automatic Silent profile")
    group.add_argument("--auto-if-owned", action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--set-profile", metavar="PROFILE", help="change persistent profile; daemon reloads it live")
    group.add_argument("--print-config", action="store_true", help="print validated config JSON")
    parser.add_argument("--profile", metavar="PROFILE", help="override profile for this foreground run")
    parser.add_argument("-v", "--verbosity", type=int, choices=(0, 1, 2), nargs="?", const=2,
                        default=0, metavar="{0,1,2}",
                        help="log detail: 0 = friendly (default), 1 = standard, 2 = debug")
    parser.add_argument("--verbose", dest="verbosity", action="store_const", const=2,
                        help="backward-compatible alias for -v 2 (debug logging)")
    parser.add_argument("--samples", type=int, default=None, help="finite sample count (requires --dry-run)")
    parser.add_argument("--no-dashboard", action="store_true", help="disable local dashboard for this run")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)
    set_console_verbosity(args.verbosity)
    if args.samples is not None and (not args.dry_run or args.samples < 1 or args.samples > 10000):
        parser.error("--samples requires --dry-run and must be between 1 and 10000")
    if args.status:
        return print_status()
    if args.doctor:
        return print_doctor()
    if args.print_config:
        return print_config()
    if args.auto:
        return restore_auto_command()
    if args.auto_if_owned:
        return restore_auto_command(only_if_owned=True)
    if args.set_profile:
        if os.geteuid() != 0:
            LOG.error("--set-profile requires root")
            return 2
        try:
            set_persistent_profile(args.set_profile)
            saved_cfg = load_config()
            label = profile_metadata(saved_cfg, args.set_profile)["label"]
        except Exception as exc:
            LOG.error("Could not set profile: %s", exc)
            return 1
        print(f"Default profile set to {label}. A running controller will reload it within a few seconds.")
        return 0
    try:
        config = load_config()
    except Exception as exc:
        LOG.error("Configuration error: %s", exc)
        return 2
    if args.profile and not profile_exists(config, args.profile):
        parser.error(f"unknown profile: {args.profile}")
    if args.dry_run and args.samples is None:
        args.samples = 12
    if not args.dry_run:
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
        signal.signal(signal.SIGUSR1, signal_handler)
    return run_controller(args.dry_run, args.samples, args.profile, args.no_dashboard)


if __name__ == "__main__":
    sys.exit(main())
