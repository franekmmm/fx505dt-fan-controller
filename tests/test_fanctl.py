import importlib.util
import io
import logging
import re
import http.client
import json
import tempfile
import threading
import sys
import unittest
from unittest import mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "fx505dt-fanctl.py"
spec = importlib.util.spec_from_file_location("fx505dt_fanctl_test", SCRIPT)
fanctl = importlib.util.module_from_spec(spec)
assert spec and spec.loader
sys.modules[spec.name] = fanctl
spec.loader.exec_module(fanctl)


class CliVerbosityTests(unittest.TestCase):
    def test_three_public_verbosity_levels_parse(self):
        parser = fanctl.build_argument_parser()
        self.assertEqual(parser.parse_args([]).verbosity, 0)
        self.assertEqual(parser.parse_args(["-v", "0"]).verbosity, 0)
        self.assertEqual(parser.parse_args(["-v", "1"]).verbosity, 1)
        self.assertEqual(parser.parse_args(["--verbosity", "2"]).verbosity, 2)
        self.assertEqual(parser.parse_args(["-v"]).verbosity, 2)

    def test_old_verbose_flag_remains_a_debug_compatibility_alias(self):
        self.assertEqual(fanctl.build_argument_parser().parse_args(["--verbose"]).verbosity, 2)

    def test_operational_cli_options_are_retained(self):
        parser = fanctl.build_argument_parser()
        option_cases = {
            "--dry-run": "dry_run",
            "--status": "status",
            "--doctor": "doctor",
            "--auto": "auto",
            "--auto-if-owned": "auto_if_owned",
            "--print-config": "print_config",
            "--no-dashboard": "no_dashboard",
        }
        for option, destination in option_cases.items():
            with self.subTest(option=option):
                self.assertTrue(getattr(parser.parse_args([option]), destination))
        self.assertEqual(parser.parse_args(["--set-profile", "balanced"]).set_profile, "balanced")
        self.assertEqual(parser.parse_args(["--profile", "silent"]).profile, "silent")
        self.assertEqual(parser.parse_args(["--dry-run", "--samples", "5"]).samples, 5)

    def test_expected_ec_recovery_details_are_hidden_only_in_friendly_mode(self):
        record = logging.LogRecord("fx505dt-fanctl", logging.WARNING, __file__, 1,
                                   "EC recovery detail", (), None)
        record.ec_recovery_detail = True
        filter_ = fanctl.FriendlyVerbosityFilter()
        with mock.patch.object(fanctl, "LOG_VERBOSITY", 0):
            self.assertFalse(filter_.filter(record))
        with mock.patch.object(fanctl, "LOG_VERBOSITY", 1):
            self.assertTrue(filter_.filter(record))
        with mock.patch.object(fanctl, "LOG_VERBOSITY", 2):
            self.assertTrue(filter_.filter(record))

    def test_actionable_errors_are_never_filtered_in_friendly_mode(self):
        record = logging.LogRecord("fx505dt-fanctl", logging.CRITICAL, __file__, 1,
                                   "Raw temperature emergency", (), None)
        filter_ = fanctl.FriendlyVerbosityFilter()
        with mock.patch.object(fanctl, "LOG_VERBOSITY", 0):
            self.assertTrue(filter_.filter(record))

    def test_only_known_full_on_flag_state_is_classified_as_expected_recovery(self):
        self.assertTrue(fanctl.is_expected_ec_flag_state_error(
            "EC full-on flags did not remain clear after 1 recovery attempt"))
        self.assertFalse(fanctl.is_expected_ec_flag_state_error("ACPI call failed: permission denied"))
        self.assertFalse(fanctl.is_expected_ec_flag_state_error("EC register read returned malformed data"))


class ConfigTests(unittest.TestCase):
    def test_default_profile_is_balanced(self):
        self.assertEqual(fanctl.DEFAULT_CONFIG["profile"], "balanced")

    def test_profile_names_are_universal(self):
        self.assertEqual(set(fanctl.PROFILES), {"silent", "balanced", "performance"})

    def test_all_curves_are_monotonic_and_reach_full_at_82(self):
        cfg = fanctl.validate_config(fanctl.DEFAULT_CONFIG)
        for profile in fanctl.PROFILES:
            for fan in ("cpu", "gpu"):
                curve = fanctl.validate_curve(cfg["curves"][profile][fan], f"{profile}.{fan}")
                self.assertEqual(curve[-1], (82.0, 255))
                self.assertTrue(all(b[0] > a[0] for a, b in zip(curve, curve[1:])))
                self.assertTrue(all(b[1] >= a[1] for a, b in zip(curve, curve[1:])))

    def test_custom_curve_rejects_pwm_below_floor(self):
        curve = [[40, 49], [82, 255]]
        with self.assertRaises(ValueError):
            fanctl.validate_curve(curve, "bad")

    def test_custom_curve_rejects_non_monotonic_temperature(self):
        with self.assertRaises(ValueError):
            fanctl.validate_curve([[40, 50], [39, 80], [82, 255]], "bad")

    def test_custom_curve_must_reach_full_before_emergency_point(self):
        with self.assertRaises(ValueError):
            fanctl.validate_curve([[40, 50], [83, 255]], "bad")

    def test_config_rejects_non_integer_dashboard_port(self):
        with self.assertRaises(ValueError):
            fanctl.validate_config({"dashboard_port": True})
        with self.assertRaises(ValueError):
            fanctl.validate_config({"dashboard_port": "8765"})

    def test_config_rejects_non_finite_poll_interval(self):
        with self.assertRaises(ValueError):
            fanctl.validate_config({"poll_seconds": float("nan")})

    def test_config_rejects_boolean_curve_values(self):
        with self.assertRaises(ValueError):
            fanctl.validate_curve([[40, 50], [60, True], [82, 255]], "boolean")

    def test_config_rejects_unknown_top_level_keys(self):
        with self.assertRaisesRegex(ValueError, "unknown configuration keys"):
            fanctl.validate_config({"profile": "balanced", "proifle": "silent"})

    def test_profile_ramp_order(self):
        self.assertLess(fanctl.rise_limit_for(65, "silent"), fanctl.rise_limit_for(65, "balanced"))
        self.assertLess(fanctl.rise_limit_for(65, "balanced"), fanctl.rise_limit_for(65, "performance"))

    def test_balanced_default_curve_is_quiet_at_low_temperatures(self):
        cpu, gpu = fanctl._profile_curves(fanctl.DEFAULT_CONFIG, "balanced")
        self.assertEqual(cpu, [(40.0, 50), (63.0, 50), (66.0, 55), (69.0, 80),
                               (72.0, 120), (75.0, 165), (78.0, 205), (80.0, 235), (82.0, 255)])
        self.assertEqual(gpu, [(40.0, 50), (63.0, 50), (66.0, 58), (69.0, 88),
                               (72.0, 130), (75.0, 180), (78.0, 220), (80.0, 245), (82.0, 255)])


class CurveAndControlTests(unittest.TestCase):
    def test_interpolation(self):
        curve = [(40.0, 50), (60.0, 100), (80.0, 200), (82.0, 255)]
        self.assertEqual(fanctl.interpolate(30, curve), 50)
        self.assertEqual(fanctl.interpolate(50, curve), 75)
        self.assertEqual(fanctl.interpolate(100, curve), 255)

    def test_sensor_mixing(self):
        cpu, gpu = fanctl.derive_fan_temperatures(70, 48, 48)
        self.assertEqual(cpu, 70)
        self.assertEqual(gpu, 62)

    def test_nvme_offset_does_not_dominate(self):
        self.assertEqual(fanctl.derive_fan_temperatures(45, 45, 55), (45, 45))

    def test_slew(self):
        self.assertEqual(fanctl.slew(50, 100, 4, 6), 54)
        self.assertEqual(fanctl.slew(100, 50, 4, 6), 94)
        self.assertEqual(fanctl.slew(None, 100, 4, 6), 100)

    def test_filter(self):
        f = fanctl.TemperatureFilter()
        f.value = 50
        self.assertAlmostEqual(f.update(70, .2, .4, 75, .2), 54)
        self.assertAlmostEqual(f.update(50, .2, .4, 75, .2), 53.2)

    def test_acpi_null_byte_normalisation(self):
        self.assertEqual(fanctl.normalise_acpi_output("0xbc\x00", "RR_M"), "0xbc")
        self.assertEqual(fanctl.normalise_acpi_output(" 0x1\x00\n", "PTP2"), "0x1")

    def test_acpi_not_called_rejected(self):
        with self.assertRaises(RuntimeError):
            fanctl.normalise_acpi_output("not called", "test")

    def test_read_ec_flags_accepts_acpi_null_terminated_hex_values(self):
        with mock.patch.object(fanctl, "_acpi_call_raw", side_effect=["0xfc\x00", "0xfd\x00"]):
            self.assertEqual(fanctl.read_ec_flags(), (0xFC, 0xFD))

    def test_optional_temperature_formatting(self):
        self.assertEqual(fanctl.format_optional_temperature(47.85), "47.9 C")
        self.assertEqual(fanctl.format_optional_temperature(None), "n/a")
        self.assertEqual(fanctl.format_optional_temperature(float("nan")), "n/a")

    def test_optional_pwm_formatting(self):
        self.assertEqual(fanctl.format_pwm(50), "50 (19.6%)")
        self.assertEqual(fanctl.format_pwm(None), "N/A")
        self.assertEqual(fanctl.format_pwm(999), "N/A")

    def test_rpm_telemetry_zero_and_missing_are_not_treated_as_fan_failure(self):
        self.assertIn("not proof the fan is stopped", fanctl.describe_fan_rpm_telemetry(None))
        self.assertIn("not proof the fan is stopped", fanctl.describe_fan_rpm_telemetry(0))
        self.assertIn("best-effort firmware telemetry", fanctl.describe_fan_rpm_telemetry(1800))

    def test_pre_alarm_logging_with_nvme_does_not_crash(self):
        temps = fanctl.Temps(78.5, 54.0, 47.9, 55.0, 0.0, 1.2, 20.0)
        with self.assertLogs("fx505dt-fanctl", level="WARNING") as captured:
            fanctl.log_high_temperature_warning("High temperature warning", temps)
        self.assertIn("NVMe 47.9 C", captured.output[0])


class DoctorOutputTests(unittest.TestCase):
    class InteractiveOutput(io.StringIO):
        def isatty(self):
            return True

    def _run_doctor(self, output, bios="FX505DT.316"):
        text_values = {
            "/sys/class/dmi/id/product_name": "ASUS TUF Gaming FX505DT",
            "/sys/class/dmi/id/bios_version": bios,
            "/proc/modules": "asus_nb_wmi 123 0 - Live 0\nacpi_call 456 0 - Live 0\n",
        }
        with mock.patch("sys.stdout", output), \
             mock.patch.dict(fanctl.os.environ, {"TERM": "xterm"}, clear=True), \
             mock.patch.object(fanctl, "_read_text", side_effect=lambda path: text_values.get(str(path), "")), \
             mock.patch.object(fanctl, "_read_hwmon_max", return_value=48.0), \
             mock.patch.object(fanctl, "_run_text", return_value="NVIDIA GeForce GTX 1650, 40"), \
             mock.patch.object(fanctl, "supported_platform_description", return_value="Debian GNU/Linux 13"), \
             mock.patch.object(fanctl, "read_os_release", return_value={"ID": "debian", "VERSION_ID": "13"}), \
             mock.patch.object(fanctl, "load_config", return_value=fanctl.DEFAULT_CONFIG), \
             mock.patch.object(fanctl, "detect_competing_fan_tools", return_value=[]), \
             mock.patch.object(fanctl, "_read_asus_hwmon", return_value={"cpu_fan_rpm": 0, "gpu_fan_rpm": None}), \
             mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)), \
             mock.patch.object(fanctl.time, "sleep", return_value=None), \
             mock.patch.object(Path, "exists", return_value=True):
            return fanctl.print_doctor()

    def test_doctor_uses_colours_in_interactive_terminal(self):
        output = self.InteractiveOutput()
        result = self._run_doctor(output, bios="FX505DT.315")
        rendered = output.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("\033[1;36m", rendered)  # heading
        self.assertIn("\033[1;32m[OK]", rendered)
        self.assertIn("\033[1;33m[WARN]", rendered)
        self.assertIn("\033[36m[INFO]", rendered)

    def test_doctor_is_plain_text_when_output_is_redirected(self):
        output = io.StringIO()
        self._run_doctor(output)
        self.assertNotIn("\033[", output.getvalue())


class PersistenceAndDashboardTests(unittest.TestCase):
    def test_dashboard_omits_redundant_curve_point_text(self):
        page = fanctl.DASHBOARD_HTML
        self.assertNotIn('id="cpuPoints"', page)
        self.assertNotIn('id="gpuPoints"', page)
        self.assertNotIn('function formatPoints', page)

    def test_profile_save_and_reload(self):
        previous = fanctl.CONFIG_FILE
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.CONFIG_FILE = Path(td) / "config.json"
                fanctl.save_config(fanctl.DEFAULT_CONFIG)
                fanctl.set_persistent_profile("performance")
                self.assertEqual(fanctl.load_config()["profile"], "performance")
        finally:
            fanctl.CONFIG_FILE = previous

    def test_startup_banner_is_aligned_and_dry_run_does_not_claim_dashboard_started(self):
        class TTY(io.StringIO):
            def isatty(self):
                return True

        output = TTY()
        with mock.patch.object(fanctl.sys, "stdout", output):
            fanctl.print_startup_banner("balanced", dry_run=True)
        plain = re.sub(r"\x1b\[[0-9;]*m", "", output.getvalue())
        frame = [line for line in plain.splitlines() if line.startswith(("╭", "│", "├", "╰"))]
        self.assertTrue(frame)
        self.assertEqual(len({len(line) for line in frame}), 1)
        self.assertIn("DRY RUN — NO FAN WRITES", plain)
        self.assertIn("Dashboard: not started during dry run", plain)
        self.assertNotIn("http://127.0.0.1", plain)

    def test_dashboard_uses_controller_version_placeholder(self):
        self.assertIn("v__VERSION__ · local dashboard · this laptop only", fanctl.DASHBOARD_HTML)
        self.assertNotIn("v0.", fanctl.DASHBOARD_HTML)
        self.assertEqual(fanctl.DashboardHandler.server_version, f"FX505DTDashboard/{fanctl.VERSION}")

    def test_dashboard_has_visual_draggable_curve_editors_and_rpm_explanation(self):
        page = fanctl.DASHBOARD_HTML
        self.assertIn('id="cpuGraph"', page)
        self.assertIn('id="gpuGraph"', page)
        self.assertIn("setPointerCapture", page)
        self.assertIn("ArrowLeft", page)
        self.assertNotIn('id="cpuCurve"', page)
        self.assertNotIn('id="gpuCurve"', page)
        self.assertIn("0 RPM", page)
        self.assertIn("not a reliable fan-health test", page)
        self.assertIn('id="profileSelect"', page)
        self.assertIn("Default · ", page)
        self.assertIn("setInterval(refresh,2500)", page)
        self.assertIn("live-line", page)
        self.assertIn("function axisFor(points,liveTemp=null)", page)
        self.assertIn("Math.min(first-5,live-5)", page)
        self.assertIn("latestStatus.profile===selectedProfile&&!curveDirty", page)
        self.assertIn("slugFromName", page)

    def test_installer_checks_required_runtime_dependencies_before_install(self):
        installer = (SCRIPT.parent / "install.sh").read_text(encoding="utf-8")
        for required in ("modprobe acpi_call", "k10temp", "nvidia-smi",
                         "/proc/acpi/call", "Checking required dependencies",
                         "systemctl modprobe install ln cp chmod dirname cat date sed tail tr",
                         "NO_COLOR", "section()", "Installation complete"):
            self.assertIn(required, installer)
        header = next(line for line in installer.splitlines() if "FAN CONTROLLER · INSTALLER" in line)
        fmt = re.search(r"printf '([^']+)'", header).group(1)
        visible = fmt.replace("%b", "").replace(r"\n", "")
        self.assertEqual(len(visible), 62, "installer banner borders should align")

    def test_custom_profile_name_generates_safe_unique_id(self):
        existing = {"quiet-mode": {}, "quiet-mode-2": {}}
        self.assertEqual(fanctl.custom_profile_id_from_label("Quiet Mode", existing), "quiet-mode-3")
        self.assertEqual(fanctl.custom_profile_id_from_label("Tést / Gaming!", {}), "test-gaming")

    def test_custom_profile_save_generates_id_when_missing_and_survives_reload(self):
        previous = fanctl.CONFIG_FILE
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.CONFIG_FILE = Path(td) / "config.json"
                fanctl.save_config(fanctl.DEFAULT_CONFIG)
                curves = fanctl.DEFAULT_CONFIG["curves"]["balanced"]
                saved = fanctl.save_custom_profile("", "Quiet desk setup", curves["cpu"], curves["gpu"])
                self.assertEqual(saved, "custom:quiet-desk-setup")
                cfg = fanctl.load_config()
                self.assertEqual(cfg["profile"], saved)
                self.assertEqual(cfg["custom_profiles"]["quiet-desk-setup"]["label"], "Quiet desk setup")
        finally:
            fanctl.CONFIG_FILE = previous

    def test_profile_catalog_default_is_balanced_and_dropdown_groups_custom_profiles(self):
        cfg = fanctl.validate_config(fanctl.DEFAULT_CONFIG)
        self.assertEqual(cfg["profile"], "balanced")
        catalog = fanctl.profile_catalog(cfg)
        self.assertIn("balanced", [entry["id"] for entry in catalog])
        page = fanctl.DASHBOARD_HTML
        self.assertIn("default_profile", fanctl.DASHBOARD_HTML)
        self.assertIn("Your saved profiles", page)

    def test_dashboard_binds_loopback_and_profile_post_requires_token(self):
        previous = fanctl.CONFIG_FILE
        server = None
        thread = None
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.CONFIG_FILE = Path(td) / "config.json"
                fanctl.save_config(fanctl.DEFAULT_CONFIG)
                snapshot = fanctl.RuntimeSnapshot({}, threading.Lock())
                server = fanctl.DashboardServer(0, snapshot)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                self.assertEqual(server.server_address[0], "127.0.0.1")
                port = server.server_port
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                body = json.dumps({"profile": "silent"})
                conn.request("POST", "/api/profile", body=body, headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-FX505DT-Token": "wrong-token",
                })
                response = conn.getresponse()
                self.assertEqual(response.status, 403)
                response.read()
                conn.close()
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("POST", "/api/profile", body=body, headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-FX505DT-Token": server.csrf_token,
                })
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                response.read()
                conn.close()
                self.assertEqual(fanctl.load_config()["profile"], "silent")
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("GET", "/api/profiles")
                response = conn.getresponse()
                catalog = json.loads(response.read())
                conn.close()
                self.assertEqual(catalog["active"], "silent")
                self.assertEqual(catalog["default_profile"], "balanced")
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join(timeout=3)
            fanctl.CONFIG_FILE = previous

    def test_dashboard_custom_profile_post_persists_named_curve(self):
        previous = fanctl.CONFIG_FILE
        server = None
        thread = None
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.CONFIG_FILE = Path(td) / "config.json"
                fanctl.save_config(fanctl.DEFAULT_CONFIG)
                snapshot = fanctl.RuntimeSnapshot({}, threading.Lock())
                server = fanctl.DashboardServer(0, snapshot)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                port = server.server_port
                curve_cpu = fanctl.DEFAULT_CONFIG["curves"]["balanced"]["cpu"]
                curve_gpu = fanctl.DEFAULT_CONFIG["curves"]["balanced"]["gpu"]
                body = json.dumps({"label": "Quiet desk setup", "cpu": curve_cpu, "gpu": curve_gpu})
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("POST", "/api/custom-profile", body=body, headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-FX505DT-Token": server.csrf_token,
                })
                response = conn.getresponse()
                payload = json.loads(response.read())
                conn.close()
                self.assertEqual(response.status, 200, payload)
                self.assertEqual(payload["profile"], "custom:quiet-desk-setup")
                cfg = fanctl.load_config()
                self.assertEqual(cfg["custom_profiles"]["quiet-desk-setup"]["label"], "Quiet desk setup")
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join(timeout=3)
            fanctl.CONFIG_FILE = previous

    def test_dashboard_custom_profile_post_returns_clear_curve_validation_error(self):
        previous = fanctl.CONFIG_FILE
        server = None
        thread = None
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.CONFIG_FILE = Path(td) / "config.json"
                fanctl.save_config(fanctl.DEFAULT_CONFIG)
                snapshot = fanctl.RuntimeSnapshot({}, threading.Lock())
                server = fanctl.DashboardServer(0, snapshot)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                port = server.server_port
                body = json.dumps({"label": "Invalid curve", "cpu": [[40, 49], [82, 255]],
                                   "gpu": fanctl.DEFAULT_CONFIG["curves"]["balanced"]["gpu"]})
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                conn.request("POST", "/api/custom-profile", body=body, headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{port}",
                    "X-FX505DT-Token": server.csrf_token,
                })
                response = conn.getresponse()
                payload = json.loads(response.read())
                conn.close()
                self.assertEqual(response.status, 400)
                self.assertIn("PWM must be in", payload["error"])
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None:
                thread.join(timeout=3)
            fanctl.CONFIG_FILE = previous

    def test_dashboard_bind_failure_is_non_fatal(self):
        cfg = fanctl.validate_config(fanctl.DEFAULT_CONFIG)
        snapshot = fanctl.RuntimeSnapshot({}, threading.Lock())
        with mock.patch.object(fanctl, "DashboardServer", side_effect=OSError("address already in use")):
            server, thread = fanctl.start_dashboard(cfg, snapshot)
        self.assertIsNone(server)
        self.assertIsNone(thread)

    def test_competing_fan_tool_detection_logs_warning(self):
        with mock.patch.object(fanctl, "detect_competing_fan_tools", return_value=[(123, "coolercontrold")]):
            with self.assertLogs("fx505dt-fanctl", level="WARNING") as captured:
                found = fanctl.log_competing_fan_tools()
        self.assertEqual(found, [(123, "coolercontrold")])
        self.assertIn("may compete for ASUS EC control", captured.output[0])

    def test_manual_auto_refuses_to_write_when_competing_fan_manager_is_active(self):
        with mock.patch.object(fanctl.os, "geteuid", return_value=0), \
             mock.patch.object(fanctl, "detect_competing_fan_tools", return_value=[(4321, "coolercontrold")]), \
             mock.patch.object(fanctl, "restore_firmware_auto") as restore:
            self.assertEqual(fanctl.restore_auto_command(only_if_owned=False), 1)
        restore.assert_not_called()

    def test_systemd_auto_if_owned_skips_when_marker_absent(self):
        previous = fanctl.OWNERSHIP_MARKER
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.OWNERSHIP_MARKER = Path(td) / "owned"
                with mock.patch.object(fanctl.os, "geteuid", return_value=0), \
                     mock.patch.object(fanctl, "restore_firmware_auto") as restore:
                    self.assertEqual(fanctl.restore_auto_command(only_if_owned=True), 0)
                restore.assert_not_called()
        finally:
            fanctl.OWNERSHIP_MARKER = previous

    def test_systemd_auto_if_owned_clears_marker_after_success(self):
        import os
        previous = fanctl.OWNERSHIP_MARKER
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.OWNERSHIP_MARKER = Path(td) / "owned"
                fanctl.OWNERSHIP_MARKER.write_text("pid=1\n", encoding="ascii")
                lock_path = Path(td) / "lock"
                lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    with mock.patch.object(fanctl.os, "geteuid", return_value=0), \
                         mock.patch.object(fanctl, "acquire_instance_lock", return_value=lock_fd), \
                         mock.patch.object(fanctl, "restore_firmware_auto", return_value=True):
                        self.assertEqual(fanctl.restore_auto_command(only_if_owned=True), 0)
                    self.assertFalse(fanctl.OWNERSHIP_MARKER.exists())
                finally:
                    try:
                        os.close(lock_fd)
                    except OSError:
                        pass
        finally:
            fanctl.OWNERSHIP_MARKER = previous

    def test_systemd_auto_if_owned_skips_when_competing_manager_is_active(self):
        previous = fanctl.OWNERSHIP_MARKER
        try:
            with tempfile.TemporaryDirectory() as td:
                fanctl.OWNERSHIP_MARKER = Path(td) / "owned"
                fanctl.OWNERSHIP_MARKER.write_text("pid=1\n", encoding="ascii")
                with mock.patch.object(fanctl.os, "geteuid", return_value=0), \
                     mock.patch.object(fanctl, "detect_competing_fan_tools", return_value=[(4321, "coolercontrold")]), \
                     mock.patch.object(fanctl, "restore_firmware_auto") as restore:
                    self.assertEqual(fanctl.restore_auto_command(only_if_owned=True), 1)
                restore.assert_not_called()
                self.assertTrue(fanctl.OWNERSHIP_MARKER.exists())
        finally:
            fanctl.OWNERSHIP_MARKER = previous

    def test_live_controller_refuses_competing_fan_manager_before_ec_writes(self):
        import os
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "lock"
            marker_path = Path(td) / "owned"
            marker_contents = "pid=999\nversion=previous-session\n"
            marker_path.write_text(marker_contents, encoding="ascii")
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with mock.patch.object(fanctl.os, "geteuid", return_value=0), \
                     mock.patch.object(fanctl, "acquire_instance_lock", return_value=lock_fd), \
                     mock.patch.object(fanctl, "OWNERSHIP_MARKER", marker_path), \
                     mock.patch.object(fanctl, "check_model"), \
                     mock.patch.object(fanctl, "check_live_compatibility"), \
                     mock.patch.object(fanctl, "detect_competing_fan_tools", return_value=[(4321, "coolercontrold")]), \
                     mock.patch.object(fanctl, "restore_firmware_auto") as restore:
                    result = fanctl.run_controller(False, 1, "balanced", True)
                self.assertEqual(result, 1)
                restore.assert_not_called()
                self.assertEqual(marker_path.read_text(encoding="ascii"), marker_contents)
            finally:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

    def test_stale_status_is_marked(self):
        data = {"mode": "adaptive", "updated_epoch": 100.0}
        stale = fanctl.mark_status_stale(data, now_epoch=120.0)
        self.assertEqual(stale["mode"], "stale")
        self.assertIn("stale", stale["alert"].lower())

    def test_live_control_refuses_unvalidated_distribution(self):
        with mock.patch.object(fanctl, "read_os_release", return_value={"ID": "arch", "VERSION_ID": "rolling", "NAME": "Arch Linux"}):
            with self.assertRaisesRegex(RuntimeError, "only on Debian 13"):
                fanctl.check_supported_distro()

    def test_live_control_refuses_unverified_bios(self):
        with mock.patch.object(fanctl, "check_model", return_value="ASUS TUF FX505DT"), \
             mock.patch.object(fanctl, "_read_text", return_value="FX505DT.315"):
            with self.assertRaises(RuntimeError):
                fanctl.check_live_compatibility()

    def test_prealarm_run_with_nvme_does_not_crash(self):
        temps = fanctl.Temps(79.0, 45.0, 47.9, 79.0, 0.0, 1.2, 35.0)
        hw = {"cpu_fan_rpm": None, "gpu_fan_rpm": 1700, "pwm1": 50,
              "pwm1_enable": 1, "pwm2": None, "pwm2_enable": 0}
        with mock.patch.object(fanctl, "check_model"), \
             mock.patch.object(fanctl, "read_temperatures", return_value=temps), \
             mock.patch.object(fanctl, "_read_asus_hwmon", return_value=hw), \
             mock.patch.object(fanctl, "_write_status"), \
             mock.patch.object(fanctl.time, "sleep", return_value=None), \
             mock.patch.object(fanctl, "boot_suspend_offset", return_value=None):
            result = fanctl.run_controller(True, 1, "balanced", True)
        self.assertEqual(result, 0)

    def test_dry_run_with_no_initial_sensors_returns_clean_error(self):
        with mock.patch.object(fanctl, "check_model"), \
             mock.patch.object(fanctl, "_read_profile_config", return_value=fanctl.DEFAULT_CONFIG), \
             mock.patch.object(fanctl, "read_temperatures", side_effect=RuntimeError("sensor unavailable")), \
             mock.patch.object(fanctl.time, "sleep", return_value=None):
            result = fanctl.run_controller(True, 1, "balanced", True)
        self.assertEqual(result, 1)

    def test_live_controller_stays_in_sensor_failsafe_if_initial_sensors_are_unavailable(self):
        import contextlib
        import os

        temps = fanctl.Temps(55.0, 45.0, 46.0, 55.0, 0.0, 1.0, 10.0)
        hw = {"cpu_fan_rpm": None, "gpu_fan_rpm": 1700, "pwm1": 50,
              "pwm1_enable": 1, "pwm2": None, "pwm2_enable": 0}
        status = mock.Mock()
        reads = [RuntimeError("NVIDIA sensor unavailable")] * 3 + [temps, temps, temps]
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "lock"
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with contextlib.ExitStack() as stack:
                    patchers = [
                        mock.patch.object(fanctl.os, "geteuid", return_value=0),
                        mock.patch.object(fanctl, "acquire_instance_lock", return_value=lock_fd),
                        mock.patch.object(fanctl, "check_model"),
                        mock.patch.object(fanctl, "check_live_compatibility"),
                        mock.patch.object(fanctl, "_read_profile_config", return_value=fanctl.DEFAULT_CONFIG),
                        mock.patch.object(fanctl, "restore_firmware_auto", return_value=True),
                        mock.patch.object(fanctl, "read_temperatures", side_effect=reads),
                        mock.patch.object(fanctl, "ensure_safety_cooling", return_value=(True, False)),
                        mock.patch.object(fanctl, "boot_suspend_offset", return_value=None),
                        mock.patch.object(fanctl, "notify_systemd"),
                        mock.patch.object(fanctl, "HistoryWriter"),
                        mock.patch.object(fanctl, "_read_asus_hwmon", return_value=hw),
                        mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)),
                        mock.patch.object(fanctl, "_write_status", status),
                        mock.patch.object(fanctl, "set_fan_pwm"),
                        mock.patch.object(fanctl.time, "sleep", return_value=None),
                        mock.patch.dict(fanctl.os.environ, {}, clear=False),
                        # Keep controller ownership state inside this test's temp directory.
                        mock.patch.object(fanctl, "OWNERSHIP_MARKER", Path(td) / "owned"),
                    ]
                    active = [stack.enter_context(p) for p in patchers]
                    safety = active[7]
                    result = fanctl.run_controller(False, 1, "balanced", True)
                self.assertEqual(result, 0)
                self.assertGreaterEqual(safety.call_count, 2)
                payloads = [call.args[1] for call in status.call_args_list if len(call.args) > 1]
                self.assertTrue(any(payload.get("mode") == "sensor-failsafe" for payload in payloads))
            finally:
                # run_controller closes the lock descriptor in its finally block.
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

    def test_dry_run_never_writes_fan_pwm(self):
        temps = fanctl.Temps(55.0, 45.0, 46.0, 55.0, 0.0, 1.0, 10.0)
        hw = {"cpu_fan_rpm": None, "gpu_fan_rpm": 1700, "pwm1": 50,
              "pwm1_enable": 1, "pwm2": None, "pwm2_enable": 0}
        with mock.patch.object(fanctl, "check_model"), \
             mock.patch.object(fanctl, "read_temperatures", return_value=temps), \
             mock.patch.object(fanctl, "_read_asus_hwmon", return_value=hw), \
             mock.patch.object(fanctl, "_write_status"), \
             mock.patch.object(fanctl.time, "sleep", return_value=None), \
             mock.patch.object(fanctl, "boot_suspend_offset", return_value=None), \
             mock.patch.object(fanctl, "set_fan_pwm") as writer:
            result = fanctl.run_controller(True, 2, "balanced", True)
        self.assertEqual(result, 0)
        writer.assert_not_called()


class EcRecoveryRegressionTests(unittest.TestCase):
    def test_safety_cooling_refuses_acpi_access_on_unsupported_platform(self):
        with mock.patch.object(fanctl, "check_live_compatibility", side_effect=RuntimeError("wrong BIOS")), \
             mock.patch.object(fanctl, "read_ec_forced_full_state") as read_state, \
             mock.patch.object(fanctl, "request_full_fans") as full_fans:
            result = fanctl.ensure_safety_cooling("test")
        self.assertEqual(result, (False, False))
        read_state.assert_not_called()
        full_fans.assert_not_called()

    def test_reset_reloads_profile_before_ec_register_writes(self):
        events = []

        class RecordingPolicyPath:
            def __init__(self, path):
                self.path = path

            def exists(self):
                return True

            def write_text(self, text, encoding="ascii"):
                events.append(("policy", text.strip()))
                return self.path.write_text(text, encoding=encoding)

            def __str__(self):
                return str(self.path)

        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            policy_file = Path(td) / "throttle_thermal_policy"
            policy_file.write_text("1\n")
            fanctl.THERMAL_POLICY_FILE = RecordingPolicyPath(policy_file)

            def fake_acpi(expr, accepted=("0x0", "0x1")):
                events.append(("acpi", expr))
                return "0x1"

            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", side_effect=fake_acpi), \
                 mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                result = fanctl.reset_ec_fan_state(policy=2, attempts=1, settle_window=False)
            self.assertEqual(result, (0xBC, 0xBD))
            self.assertEqual(events[0], ("policy", "2"))
            self.assertIn("WR_M 0x0520 0x92", events[1][1])
            self.assertIn("WR_M 0x0521 0xbc", events[2][1])
            self.assertFalse(any("PTP2" in event[1] for event in events if event[0] == "acpi"))
        fanctl.THERMAL_POLICY_FILE = original

    def test_ptp2_fallback_runs_before_wr_m_when_sysfs_policy_is_missing(self):
        events = []
        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            fanctl.THERMAL_POLICY_FILE = Path(td) / "missing-policy-file"

            def fake_acpi(expr, accepted=("0x0", "0x1")):
                events.append(expr)
                return "0x1"

            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", side_effect=fake_acpi), \
                 mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                fanctl.reset_ec_fan_state(policy=2, attempts=1, settle_window=False)
            self.assertIn("PTP2", events[0])
            self.assertIn("WR_M 0x0520 0x92", events[1])
        fanctl.THERMAL_POLICY_FILE = original

    def test_firmware_restore_failure_requests_maximum_cooling(self):
        with mock.patch.object(fanctl, "check_live_compatibility"), \
             mock.patch.object(fanctl, "reset_ec_fan_state", side_effect=RuntimeError("flags stuck")), \
             mock.patch.object(fanctl, "request_full_fans", return_value=True) as full_fans:
            self.assertFalse(fanctl.restore_firmware_auto())
            full_fans.assert_called_once()

    def test_default_settling_window_is_thirty_seconds_and_explains_wait(self):
        self.assertEqual(fanctl.EC_POST_RESET_VERIFY_SECONDS, 30.0)
        with mock.patch.object(fanctl, "check_live_compatibility"), \
             mock.patch.object(fanctl, "_reload_firmware_fan_table", return_value="throttle_thermal_policy=2"), \
             mock.patch.object(fanctl, "_replay_ec_fan_initialisation", return_value=(0xBC, 0xBD)), \
             mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)), \
             mock.patch.object(fanctl, "notify_systemd"), \
             mock.patch.object(fanctl.time, "sleep", return_value=None):
            with self.assertLogs("fx505dt-fanctl", level="INFO") as captured:
                fanctl.reset_ec_fan_state(policy=2, attempts=1, settle_window=True)
        joined = "\n".join(captured.output)
        self.assertIn("waiting up to 30 seconds", joined)
        self.assertIn("Please wait", joined)
        self.assertIn("fan-curve requests are paused", joined)
        self.assertIn("30/30 seconds elapsed", joined)

    def test_fast_shutdown_restore_skips_delayed_settling_window(self):
        with mock.patch.object(fanctl, "check_live_compatibility"), \
             mock.patch.object(fanctl, "reset_ec_fan_state", return_value=(0xBC, 0xBD)) as reset:
            self.assertTrue(fanctl.restore_firmware_auto(settle_window=False))
        reset.assert_called_once_with(policy=2, attempts=fanctl.EC_RESET_MAX_ATTEMPTS,
                                      settle_window=False)

    def test_reset_retries_once_when_flags_remain(self):
        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            policy_file = Path(td) / "throttle_thermal_policy"
            policy_file.write_text("0\n")
            fanctl.THERMAL_POLICY_FILE = policy_file
            reads = iter([(0xFC, 0xFD), (0xBC, 0xBD)] + [(0xBC, 0xBD)] * fanctl.EC_VERIFY_SAMPLES)
            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", return_value="0x1"), \
                 mock.patch.object(fanctl, "read_ec_flags", side_effect=lambda: next(reads)), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                result = fanctl.reset_ec_fan_state(policy=2, attempts=2, settle_window=False)
            self.assertEqual(result, (0xBC, 0xBD))
        fanctl.THERMAL_POLICY_FILE = original

    def test_reset_fails_when_forced_full_flags_persist(self):
        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            policy_file = Path(td) / "throttle_thermal_policy"
            policy_file.write_text("0\n")
            fanctl.THERMAL_POLICY_FILE = policy_file
            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", return_value="0x1"), \
                 mock.patch.object(fanctl, "read_ec_flags", return_value=(0xFC, 0xFD)), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "did not remain clear"):
                    fanctl.reset_ec_fan_state(policy=2, attempts=2, settle_window=False)
        fanctl.THERMAL_POLICY_FILE = original

    def test_runtime_repair_uses_one_bounded_reset_attempt_with_settling(self):
        with mock.patch.object(fanctl, "check_live_compatibility"), \
             mock.patch.object(fanctl, "read_ec_flags", side_effect=[(0xFC, 0xFD)]), \
             mock.patch.object(fanctl, "reset_ec_fan_state", return_value=(0xBC, 0xBD)) as reset:
            self.assertTrue(fanctl.repair_ec_flags_if_needed())
        reset.assert_called_once_with(policy=2, attempts=1, settle_window=True)

    def test_repair_does_not_call_ptp2_after_ec_writes(self):
        calls = []

        def fake_acpi(expr, accepted=("0x0", "0x1")):
            calls.append(expr)
            return "0x1"

        read_count = {"value": 0}

        def stable_after_first_read():
            read_count["value"] += 1
            return (0xFC, 0xFD) if read_count["value"] == 1 else (0xBC, 0xBD)

        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            policy_file = Path(td) / "throttle_thermal_policy"
            policy_file.write_text("0\n")
            fanctl.THERMAL_POLICY_FILE = policy_file
            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", side_effect=fake_acpi), \
                 mock.patch.object(fanctl, "read_ec_flags", side_effect=stable_after_first_read), \
                 mock.patch.object(fanctl, "EC_POST_RESET_VERIFY_SECONDS", 0.0), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                self.assertTrue(fanctl.repair_ec_flags_if_needed())
            self.assertEqual(len(calls), len(fanctl.EC_REPAIR_WRITES))
            self.assertFalse(any("PTP2" in call for call in calls))
        fanctl.THERMAL_POLICY_FILE = original

    def test_reset_catches_ec_reassertion_after_twenty_seconds(self):
        clear = (0xBC, 0xBD)
        forced = (0xFC, 0xFD)
        # One read from replay, four immediate confirmations, then clear
        # readings through the settling window until the 20-second reassertion.
        sequence = [clear] * 25 + [forced]
        with mock.patch.object(fanctl, "check_live_compatibility"), \
             mock.patch.object(fanctl, "_reload_firmware_fan_table", return_value="throttle_thermal_policy=2"), \
             mock.patch.object(fanctl, "_acpi_call"), \
             mock.patch.object(fanctl, "read_ec_flags", side_effect=sequence), \
             mock.patch.object(fanctl.time, "sleep", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "did not remain clear"):
                fanctl.reset_ec_fan_state(attempts=1, settle_window=True)

    def test_settle_window_detects_delayed_ec_flag_reassertion(self):
        """A short clear readback is not accepted if bit 6 returns during settling."""
        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            policy_file = Path(td) / "throttle_thermal_policy"
            policy_file.write_text("0\n")
            fanctl.THERMAL_POLICY_FILE = policy_file
            reads = iter([(0xBC, 0xBD)] + [(0xBC, 0xBD)] * fanctl.EC_VERIFY_SAMPLES
                         + [(0xBC, 0xBD), (0xFC, 0xFD)])
            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", return_value="0x1"), \
                 mock.patch.object(fanctl, "read_ec_flags", side_effect=lambda: next(reads)), \
                 mock.patch.object(fanctl, "EC_POST_RESET_VERIFY_SECONDS", 1.0), \
                 mock.patch.object(fanctl, "EC_POST_RESET_VERIFY_INTERVAL_SECONDS", 1.0), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "did not remain clear"):
                    fanctl.reset_ec_fan_state(policy=2, attempts=1, settle_window=True)
        fanctl.THERMAL_POLICY_FILE = original

    def test_settle_window_accepts_flags_that_stay_clear(self):
        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            policy_file = Path(td) / "throttle_thermal_policy"
            policy_file.write_text("0\n")
            fanctl.THERMAL_POLICY_FILE = policy_file
            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", return_value="0x1"), \
                 mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)), \
                 mock.patch.object(fanctl, "EC_POST_RESET_VERIFY_SECONDS", 2.0), \
                 mock.patch.object(fanctl, "EC_POST_RESET_VERIFY_INTERVAL_SECONDS", 1.0), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                result = fanctl.reset_ec_fan_state(policy=2, attempts=1, settle_window=True)
            self.assertEqual(result, (0xBC, 0xBD))
        fanctl.THERMAL_POLICY_FILE = original

    def test_read_ec_forced_full_state_distinguishes_clear_set_and_unreadable(self):
        with mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)):
            self.assertIs(fanctl.read_ec_forced_full_state(), False)
        with mock.patch.object(fanctl, "read_ec_flags", return_value=(0xFC, 0xFD)):
            self.assertIs(fanctl.read_ec_forced_full_state(), True)
        with mock.patch.object(fanctl, "read_ec_flags", side_effect=RuntimeError("read failed")):
            self.assertIsNone(fanctl.read_ec_forced_full_state())

    def test_restore_does_not_issue_extra_pwm_when_bios_full_on_is_confirmed(self):
        with mock.patch.object(fanctl, "check_live_compatibility"), \
             mock.patch.object(fanctl, "reset_ec_fan_state", side_effect=RuntimeError("stuck flags")), \
             mock.patch.object(fanctl, "read_ec_forced_full_state", return_value=True), \
             mock.patch.object(fanctl, "request_full_fans") as full_fans:
            self.assertFalse(fanctl.restore_firmware_auto())
            full_fans.assert_not_called()

    def test_ec_health_check_returns_unhealthy_without_raising(self):
        with mock.patch.object(fanctl, "repair_ec_flags_if_needed", side_effect=RuntimeError("flags stuck")):
            healthy, repaired, error = fanctl.check_ec_health()
        self.assertFalse(healthy)
        self.assertFalse(repaired)
        self.assertIn("flags stuck", error)

    def test_firmware_restore_replays_registers_after_policy_reload(self):
        original = fanctl.THERMAL_POLICY_FILE
        with tempfile.TemporaryDirectory() as td:
            policy_file = Path(td) / "throttle_thermal_policy"
            policy_file.write_text("0\n")
            fanctl.THERMAL_POLICY_FILE = policy_file
            calls = []

            def fake_acpi(expr, accepted=("0x0", "0x1")):
                calls.append(expr)
                return "0x1"

            with mock.patch.object(fanctl, "check_live_compatibility"), \
                 mock.patch.object(fanctl, "_acpi_call", side_effect=fake_acpi), \
                 mock.patch.object(fanctl, "read_ec_flags", return_value=(0xBC, 0xBD)), \
                 mock.patch.object(fanctl.time, "sleep", return_value=None):
                self.assertTrue(fanctl.restore_firmware_auto())
            self.assertEqual(policy_file.read_text(), "2\n")
            self.assertFalse(any("PTP2" in call for call in calls))
        fanctl.THERMAL_POLICY_FILE = original

    def test_run_controller_keeps_running_in_ec_failsafe_and_does_not_issue_low_pwm(self):
        import contextlib
        import os

        temps = fanctl.Temps(55.0, 45.0, 46.0, 55.0, 0.0, 1.0, 10.0)
        hw = {"cpu_fan_rpm": None, "gpu_fan_rpm": 1700, "pwm1": 50,
              "pwm1_enable": 1, "pwm2": None, "pwm2_enable": 0}
        status = mock.Mock()
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "lock"
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with contextlib.ExitStack() as stack:
                    patchers = [
                        mock.patch.object(fanctl.os, "geteuid", return_value=0),
                        mock.patch.object(fanctl, "acquire_instance_lock", return_value=lock_fd),
                        mock.patch.object(fanctl, "check_model"),
                        mock.patch.object(fanctl, "check_live_compatibility"),
                        mock.patch.object(fanctl, "_read_profile_config", return_value=fanctl.DEFAULT_CONFIG),
                        mock.patch.object(fanctl, "restore_firmware_auto", return_value=True),
                        mock.patch.object(fanctl, "read_temperatures", return_value=temps),
                        mock.patch.object(fanctl, "boot_suspend_offset", return_value=None),
                        mock.patch.object(fanctl, "notify_systemd"),
                        mock.patch.object(fanctl, "HistoryWriter"),
                        mock.patch.object(fanctl, "_read_asus_hwmon", return_value=hw),
                        mock.patch.object(fanctl, "read_ec_flags", return_value=(0xFC, 0xFD)),
                        mock.patch.object(fanctl, "read_ec_forced_full_state", return_value=True),
                        mock.patch.object(fanctl, "_write_status", status),
                        mock.patch.object(fanctl, "check_ec_health", return_value=(False, False, "stuck flags")),
                        mock.patch.object(fanctl, "request_full_fans"),
                        mock.patch.object(fanctl, "set_fan_pwm"),
                        mock.patch.object(fanctl.time, "sleep", return_value=None),
                        mock.patch.object(fanctl, "EC_CHECK_SECONDS", -1.0),
                        mock.patch.object(fanctl, "EC_FAULT_RETRY_SECONDS", -1.0),
                        mock.patch.object(fanctl, "EC_RETRY_SECONDS", -1.0),
                        # Keep controller ownership state inside this test's temp directory.
                        mock.patch.object(fanctl, "OWNERSHIP_MARKER", Path(td) / "owned"),
                    ]
                    active = [stack.enter_context(p) for p in patchers]
                    health = active[14]
                    full_fans = active[15]
                    low_pwm = active[16]
                    result = fanctl.run_controller(False, 2, "balanced", True)
                self.assertEqual(result, 0)
                self.assertEqual(health.call_count, 2)
                full_fans.assert_not_called()
                low_pwm.assert_not_called()
                payload = status.call_args[0][1]
                self.assertEqual(payload["mode"], "ec-failsafe")
                self.assertIsNone(payload["pwm"]["cpu"])
                self.assertIsNone(payload["pwm"]["gpu"])
            finally:
                # run_controller closes the lock descriptor in its finally block.
                try:
                    os.close(lock_fd)
                except OSError:
                    pass


class EmergencyTests(unittest.TestCase):
    def test_trip_release_dwell_and_recovery(self):
        e = fanctl.EmergencyLatch()
        active, recovery, msg = e.update(82.1, 50, 45, 0)
        self.assertTrue(active)
        self.assertFalse(recovery)
        self.assertIn("emergency", msg)
        active, recovery, msg = e.update(65, 50, 45, 1)
        self.assertTrue(active)
        self.assertFalse(recovery)
        active, recovery, msg = e.update(65, 50, 45, 14)
        self.assertFalse(active)
        self.assertTrue(recovery)
        self.assertIn("adaptive recovery", msg)

    def test_repeated_trip_does_not_repeat_transition(self):
        e = fanctl.EmergencyLatch()
        _, _, first = e.update(83, 50, 45, 0)
        _, _, second = e.update(84, 50, 45, 2)
        self.assertTrue(first)
        self.assertEqual(second, "")

    def test_new_trip_during_recovery_reenters_emergency(self):
        e = fanctl.EmergencyLatch()
        e.update(83, 50, 45, 0)
        e.update(65, 50, 45, 1)
        e.update(65, 50, 45, 14)
        active, recovery, _ = e.update(82.5, 50, 45, 15)
        self.assertTrue(active)
        self.assertFalse(recovery)

    def test_emergency_thresholds_have_hysteresis(self):
        self.assertGreater(fanctl.CPU_EMERGENCY_C, fanctl.RELEASE_CPU_C)
        self.assertGreater(fanctl.GPU_EMERGENCY_C, fanctl.RELEASE_GPU_C)
        self.assertGreater(fanctl.NVME_EMERGENCY_C, fanctl.RELEASE_NVME_C)


if __name__ == "__main__":
    unittest.main(verbosity=2)
