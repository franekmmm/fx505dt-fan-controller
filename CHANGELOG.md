# FX505DT Fan Controller 1.1.0

## Friendly three-level logging and CLI polish

- Makes the no-flag experience a friendly, concise mode. Expected EC-recovery implementation warnings and retry details are hidden there and replaced with calm status updates explaining that ASUS firmware currently retains fan control, temperature monitoring continues, curves are paused, and recovery retries automatically.
- Keeps actionable problems visible in default mode, including raw-temperature emergencies, required sensor failures, unsupported-platform conditions, competing fan managers, dashboard failures, configuration errors and failed fan-control writes.
- Adds `-v 0` as an explicit spelling of the friendly default, and `-v 1` for the standard operational log previously printed by default, including temperatures, PWM, RPM telemetry and individual EC recovery attempts.
- Adds `-v 2` for debug logging, including dashboard HTTP diagnostics. Keeps the existing `--verbose` option as a backward-compatible alias for `-v 2`.
- Adds concise periodic status updates during long EC or sensor failsafe periods, rather than printing the full two-second telemetry line every cycle. Detailed per-sample telemetry remains available with `-v 1` or `-v 2`.
- Updates systemd status text to describe firmware-retained fan control and sensor failsafe states in `systemctl status`.
- Audits and documents the existing CLI options without removing useful operations, including dry run, status, doctor, explicit firmware restore, profile selection, config inspection, headless operation and the internal systemd ownership cleanup option.

Cooling curves, PWM limits, EC recovery writes, 30-second stability verification, emergency thresholds and fast Ctrl+C restoration are unchanged in this release.

The release is software-verified for the stated target; supervised physical fan-response testing remains required on the actual laptop.
