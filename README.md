# FX505DT Fan Controller

*A small, laptop-specific fan controller for the ASUS TUF Gaming FX505DT.*

I made this because I tried a bunch of ways to get my FX505DT's fans behaving the way I wanted, and the usual options did not solve the firmware behaviour I was running into. So I started building a controller specifically for this laptop. It reads temperatures, works with the laptop's ASUS embedded-controller interface, and asks the fans to follow temperature-to-PWM curves that can be adjusted in a local web dashboard.

The goal is simple: make fan behaviour easier to understand and tune, without pretending that firmware control is perfect or hiding the safety details.

> **Supported setup:** ASUS TUF Gaming FX505DT · BIOS `FX505DT.316` · Debian 13 (Trixie). Live fan writes are deliberately restricted to this exact tested combination.

---

## Part 1 — The super-beginner guide

### What is this thing?

Think of it as a little set of instructions for your laptop's fans.

The controller keeps an eye on how warm the CPU and NVIDIA graphics chip are. It then uses a fan curve to decide what fan level to request. A curve is just a graph: as the temperature goes up, the requested fan level goes up too.

I made a local web page for it, so you can look at the temperatures and move points around on the graph instead of editing configuration files by hand. You do not need to understand Linux kernel internals to use the normal dashboard.

Under the hood, the program talks to ASUS firmware/embedded-controller interfaces. It reads temperature sensors provided by Linux, asks the ASUS firmware to reload its fan table when needed, and writes a limited set of model-specific EC values when the controller has verified that it is safe to do so. The expert section explains the details.

### Who should use it?

This project is for someone who:

- Owns an **ASUS TUF Gaming FX505DT** with BIOS **`FX505DT.316`**.
- Runs **Debian 13 (Trixie)**.
- Has the firmware/EC fan-control behaviour this project was written to work around.
- Is willing to supervise the first tests and check that air is coming from both exhausts.

It is not a universal ASUS fan utility. Do not use live fan control on another laptop model, BIOS revision or distribution. The ACPI/EC operations are specific to the tested firmware.

### A few things to know before you install

- This is a personal, model-specific project, not an official ASUS utility.
- The installer checks the required dependencies and sensors before it installs the program.
- It does **not** start the controller or enable it at boot. You get to test it first.
- Only one program should control the laptop's fans at a time. Close other fan-control software, including CoolerControl's daemon, before running this controller.
- The fan RPM numbers can be wrong. On this laptop, firmware can report `0 RPM` or `N/A` while a fan is physically spinning. RPM is not used by the control algorithm and is not a reliable fan-health test. Check airflow at both exhausts and watch temperatures instead.

### Install it

1. Download the release ZIP and extract it.
2. Open a terminal in the extracted folder—the folder that contains `install.sh`.
3. Run:

   ```bash
   sudo ./install.sh
   ```

The installer checks the laptop model, BIOS, Debian version, Python, system tools, `acpi_call`, the CPU temperature source and NVIDIA temperature reporting before it replaces or installs program files. It uses colour and clear sections in an interactive terminal; when output is redirected, it stays plain text.

If something required is missing, the installer tells you what needs attention and stops before installing the controller. It does not silently install packages or change your graphics driver.

### Do the first checks

Run these one at a time:

```bash
sudo fx505dt-fanctl --doctor
sudo fx505dt-fanctl --status
sudo fx505dt-fanctl --dry-run --samples 12
```

In normal language:

- `--doctor` checks that the laptop, BIOS, Linux sensors and required interfaces look right. It does not write fan settings.
- `--status` shows the latest controller state, if one is running.
- `--dry-run` reads temperatures and calculates example fan requests without writing to the fans.

Read any warnings before continuing. A CPU RPM value of `0` or `N/A` is not by itself a reason to assume the fan has stopped. A missing CPU/GPU temperature sensor, an unexpected BIOS version or another active fan manager is a reason to stop and investigate.

### Try it for the first time

Only continue after the checks pass and other fan-control programs are stopped.

```bash
sudo fx505dt-fanctl
```

A small styled startup panel appears in an interactive terminal. On startup, the controller performs a BIOS/EC stability check that takes up to **30 seconds**. This is expected: the selected CPU/GPU fan curves are paused while ASUS firmware cooling remains in control. Please wait for the check to finish; the controller clearly announces when your selected fan curves become active.

The controller then displays its status and opens the local dashboard at:

**http://127.0.0.1:8765/**

Keep the laptop workload light during the first test. Check that air is moving from both physical exhausts and watch the CPU/GPU temperatures. Do not start a long gaming session or benchmark until you have personally confirmed that both fans respond adequately.

To stop the foreground controller, press **Ctrl+C**. It performs a faster firmware hand-off with immediate EC verification. It skips the longer 30-second observation window because the process is exiting and needs to return control promptly. The BIOS could still reassert its flags later; the full recovery check remains enabled during startup and normal runtime recovery.

### How do I uninstall it?

If the controller is running in the foreground, stop it with Ctrl+C. If its systemd service is running, stop and disable it first:

```bash
sudo systemctl disable --now fx505dt-fanctl.service
sudo ./uninstall.sh
```

Run `uninstall.sh` from the extracted project folder. It removes the installed controller, service and dashboard. It preserves your saved configuration and backups unless you explicitly remove them yourself. The uninstall process also attempts to restore ASUS automatic cooling; do not run it while another fan manager is active.

---

## Part 2 — Everyday use and the dashboard

### The terminal commands you will actually use

| Command | What it does |
|---|---|
| `sudo fx505dt-fanctl --doctor` | Read-only compatibility checks. |
| `sudo fx505dt-fanctl --status` | Shows current/last-known state. |
| `sudo fx505dt-fanctl --dry-run --samples 12` | Calculates fan requests without EC fan-control writes. |
| `sudo fx505dt-fanctl` | Starts a supervised session with friendly, concise messages. |
| `sudo fx505dt-fanctl -v 0` | Explicitly selects the friendly default mode. |
| `sudo fx505dt-fanctl -v 1` | Shows the standard operational log, including detailed temperatures and recovery attempts. |
| `sudo fx505dt-fanctl -v 2` | Shows debug-level diagnostics, including dashboard HTTP requests. |
| `sudo fx505dt-fanctl --auto` | Requests ASUS automatic Silent cooling and performs full EC recovery verification. |
| `sudo fx505dt-fanctl --set-profile balanced` | Changes the saved profile while a running controller is active. |

There are three logging levels:

- **Level 0 (default, or `-v 0`):** friendly status updates. Expected BIOS/EC retries are explained in plain language instead of printing every low-level warning. Real temperature emergencies, missing required sensors, unsupported-platform errors, unexpected EC/ACPI read failures and fan-write failures remain visible.
- **`-v 1`:** the standard operational log that earlier releases printed by default. It includes detailed temperatures, PWM requests, RPM telemetry and individual EC recovery attempts.
- **`-v 2`:** debug mode. It includes level 1 plus lower-level diagnostics such as dashboard request logging.

The old `--verbose` flag is retained as a compatibility alias for `-v 2`. `--doctor` uses green `[OK]`, yellow `[WARN]` and cyan `[INFO]` labels in a supported interactive terminal. It remains plain text when output is redirected and respects `NO_COLOR`. The systemd service uses the friendly default mode; use `journalctl -u fx505dt-fanctl.service -f` to follow its concise messages.

### Pick a cooling profile

The dashboard has one profile dropdown:

- **Default · Balanced** — recommended everyday starting point and the factory default.
- **Silent** — gentler fan response and a quieter low-temperature region.
- **Performance** — requests stronger cooling earlier during sustained load.
- **Your saved profiles** — custom curves you have saved.

Changing the selection saves it to the laptop's configuration and the running controller reloads it. The selected profile stays saved after reboot. The controller's Balanced profile is separate from the ASUS firmware's Silent policy used when handing cooling back to the firmware.

### Make and save a custom curve

1. Select a built-in profile to use as your starting point, or select one of your saved custom profiles to edit it.
2. Give the profile a name, such as `Quiet gaming` or `Cooler desk setup`.
3. Drag points on the CPU and GPU graphs. You can also focus a point and use the arrow keys.
4. The dashed live marker moves as temperatures update. The label shows the control temperature used by that fan curve and the PWM the curve maps to that temperature. The actual current PWM command is shown separately because slew limiting and safety states can make it differ from the curve's immediate target.
5. Press **Save custom profile**. A profile ID is generated from the name, so you do not need to invent a lowercase ID yourself.

The graph focuses on the useful temperature range instead of wasting half the plot on empty space. It also draws the curve's behaviour before the first point and after the last point: below the first point, the request stays at that first PWM; above the last point, it stays at the last PWM.

The editor constrains points to keep temperatures strictly increasing and PWM non-decreasing. The final point stays at 100% PWM at or below 82°C. The minimum request is 50/255 (about 19.6%); fan-off and lower PWM requests are not supported. The server validates every curve again when you save it.

Unsaved edits are marked in the editor. Switching profiles or reloading an edited curve asks before discarding them. Saving an existing custom profile updates it; saving while a built-in profile is selected creates a new custom profile. Custom profiles are stored in `/etc/fx505dt-fanctl/config.json` and survive reboot.

### What does the live marker mean?

Each graph uses the current *control temperature* (the temperature after the controller's sensor mixing logic) rather than simply copying the large raw CPU/GPU temperature card. The white dashed line shows where that temperature intersects the graph, and the white dot shows the selected curve's interpolated PWM at that point.

If the selected profile is active, this is the active curve's current temperature position. If you are editing a different profile or have unsaved edits, it is a preview of what that curve would request. The current PWM command is labelled separately; it can differ because of filtering, ramp limits, emergency mode or an EC failsafe.

### RPM values: don't panic

The dashboard shows raw ASUS firmware tachometer telemetry when it is available. `0 RPM` and `N/A` are both possible while a fan is physically spinning. They do not prove that the fan has stopped, and a plausible RPM value does not prove that the fan is cooling properly. The controller does not use RPM to calculate its curve requests.

For supervised checks, use the physical airflow at both exhausts and the trend in CPU/GPU temperatures. PWM is also only a requested duty value; it is not measured fan speed.

### When the BIOS appears to fight the controller

You may see messages about the BIOS reasserting an EC full-on flag, recovery attempts, or `EC_FAILSAFE`. On this FX505DT/BIOS combination, the firmware can reassert the EC flag after an initially successful reset.

This message does not mean the Python program has crashed. The controller remains active, continues monitoring temperatures and pauses adaptive fan requests while EC state is unverified. It retries recovery on a bounded schedule. Once the flags have remained clear through the verification window, adaptive control can resume. The BIOS can reassert them again later, so this is mitigation and recovery—not proof of a permanent firmware fix.

### Keep other fan managers out of the way

The controller refuses live operation if it detects known competing fan managers. It does not stop or disable another program for you.

For CoolerControl, `disable` alone stops it launching automatically but does not stop a daemon that is already running. To stop it now and keep it disabled:

```bash
sudo systemctl disable --now coolercontrold.service
systemctl is-active coolercontrold.service
```

The second command should say `inactive`. The controller also checks for other common tools such as `fancontrol`, NBFC, `thinkfan` and `asusd`.

### Automatic startup

Do not enable unattended startup until you have completed supervised testing of both fans, typical temperature ramps, shutdown and suspend/resume behaviour. Once you are satisfied with those checks:

```bash
sudo systemctl enable --now fx505dt-fanctl.service
systemctl status fx505dt-fanctl.service
journalctl -u fx505dt-fanctl.service -f
```

To disable it again:

```bash
sudo systemctl disable --now fx505dt-fanctl.service
```

---

## Part 3 — Expert and developer reference

This section documents the current implementation for people who want to inspect or modify it. All firmware writes described here are specific to FX505DT BIOS `.316`; do not copy them to another ASUS laptop.

### Hardware, drivers and dependencies

Required for live control:

- Debian 13 (Trixie), systemd, Python 3.10+.
- `acpi_call` and `/proc/acpi/call`.
- AMD `k10temp` hwmon CPU temperature.
- NVIDIA driver with working `nvidia-smi` GPU temperature reporting.

`asus_nb_wmi` is preferred for the ASUS `throttle_thermal_policy` interface. A limited ACPI method fallback exists if that sysfs interface is unavailable. `sensors`/`lm-sensors`, AMD edge temperature and NVMe temperature are optional. The installer loads relevant kernel modules where possible and validates required telemetry before installing program files.

If `acpi_call` is missing, the typical Debian packages are:

```bash
sudo apt update
sudo apt install acpi-call-dkms linux-headers-$(uname -r)
sudo modprobe acpi_call
```

Secure Boot may block an unsigned DKMS module. Use the supported Debian module-signing process if needed; do not disable Secure Boot just to bypass a module error.

### Command-line reference

All existing options are retained; verbosity changes how much is logged, not the cooling algorithm.

| Option | Purpose |
|---|---|
| `--version` | Print the installed controller version and exit. |
| `--doctor` | Perform read-only hardware, BIOS, dependency and EC diagnostics. |
| `--status` | Print the latest runtime status snapshot. |
| `--dry-run` | Calculate fan requests without fan-control writes. |
| `--samples N` | Limit a dry run to a finite number of samples; requires `--dry-run`. |
| `--auto` | Request ASUS automatic Silent cooling and perform full EC verification. |
| `--set-profile PROFILE` | Change the persistent default profile; a running controller reloads it. |
| `--profile PROFILE` | Override the profile for one foreground run without changing the saved default. |
| `--print-config` | Print the validated configuration as JSON. |
| `--no-dashboard` | Run the control loop without starting the local web dashboard. |
| `-v 0` | Friendly, concise logging (also the default). |
| `-v 1` | Standard operational logging. |
| `-v 2` | Debug logging. |
| bare `-v` | Shorthand for `-v 2`. |
| `--verbose` | Backward-compatible alias for `-v 2`. |
| `--auto-if-owned` | Internal systemd cleanup operation; restores firmware only when this controller's ownership marker exists. |

`--dry-run`, `--status`, `--doctor`, `--auto`, `--set-profile` and `--print-config` are mutually exclusive one-shot operations. `--samples` is only meaningful with `--dry-run`. `--profile` and `--no-dashboard` modify a foreground controller run. The hidden `--auto-if-owned` option is used by `ExecStopPost`; it is intentionally not presented as a normal user workflow.

The default friendly mode suppresses only log records explicitly marked as expected EC-recovery implementation details, and only the known recoverable bit-6-not-clear result is classified that way. Unexpected EC/ACPI read failures stay visible. It does not globally hide warnings or errors. `-v 1` and `-v 2` display all recovery details for investigation. The service runs without verbosity flags, so it uses friendly mode by default.

### ASUS policy and EC interface

When restoring ASUS automatic cooling, the controller requests `throttle_thermal_policy=2`, the firmware Silent policy. The Linux ASUS WMI policy values are `0` default/Balanced, `1` Overboost/Performance and `2` Silent/Quiet. This is not the same thing as the controller's own selected curve profile. The firmware Silent table is the automatic fallback; the controller's Balanced/Silent/Performance profile selects its own temperature-to-PWM curves and response coefficients while adaptive control is active.

The controller reads two EC state values through the ACPI interface:

- `\_SB.PCI0.SBRG.EC0.RR_M 0x0521` — CPU fan state.
- `\_SB.PCI0.SBRG.EC0.RR_M 0x0522` — GPU fan state.

It checks bit `0x40` (bit 6) in both returned values as the firmware full-on indicator:

| Example value | Bit 6 interpretation |
|---|---|
| CPU `0xbc`, GPU `0xbd` | Clear in both values. |
| CPU `0xfc`, GPU `0xfd` | Set in both values. |

Other bits may carry additional state. The implementation specifically checks bit 6 rather than treating every bit in the register as a fault.

### Recovery sequence

The supported recovery logic is intentionally bounded:

1. Confirm the exact model, BIOS and distribution before live writes.
2. Reload the ASUS firmware fan table by requesting policy `2` via `throttle_thermal_policy`, with the existing `PTP2` fallback when needed.
3. Replay the limited initialization subset in `EC_REPAIR_WRITES`:
   - `0x0520 = 0x92`
   - `0x0521 = 0xbc`
   - `0x0522 = 0xbd`
   - `0x0523 = 0x9f`
   - `0x0524 = 0x9f`
   - `0x052b = 0x9e`
   - `0x052d = 0x01`
4. Require multiple consecutive clear readings immediately after the writes.
5. During startup, explicit `--auto`, resume and runtime recovery, observe the flags for the 30-second delayed-reassertion window before resuming adaptive low-PWM requests.
6. If the EC remains unverified, stay in `ec-failsafe`, continue reading temperatures and retry on the bounded schedule.

Foreground Ctrl+C intentionally uses a faster path: it reloads the firmware table, replays the supported initialization values and performs immediate multi-sample EC verification, but skips the 30-second observation window so the process can exit promptly. Since the process is exiting, it cannot detect a later BIOS reassertion. Systemd stop recovery uses its ownership marker and the service's cleanup path.

The code intentionally does not write `0x03e4` or `0x03e5`, treated as thermal-limit registers. It also does not call the no-return `ECDT` ACPI method through `acpi_call`; the safety of that route has not been established. Do not add EC writes or ACPI methods based solely on a successful return string.

### Temperature processing and control states

- `k10temp` provides CPU temperature; `nvidia-smi` provides NVIDIA GPU temperature.
- AMD edge and NVMe sensors are optional.
- The controller derives separate CPU/GPU control temperatures. Bounded cross-coupling lets either major heat source influence cooling for both fans.
- Temperature filters use profile-specific rise/fall response coefficients. Slew limits reduce abrupt output changes.
- Raw temperature emergency checks bypass ordinary filtering and ramp limits.

Emergency thresholds:

| Sensor | Emergency threshold |
|---|---:|
| CPU/APU | 82°C |
| NVIDIA GPU | 80°C |
| NVMe | 75°C |

The controller requests 100% PWM on both fans after a raw emergency trip. It releases emergency mode only after available sensors remain below CPU 72°C, GPU 68°C and NVMe 65°C for a 12-second dwell. Cooling then ramps down gradually. A new raw trip immediately re-enters emergency mode. Pre-alarm thresholds are CPU 78°C, NVIDIA 76°C and NVMe 70°C.

If a required sensor becomes missing or implausible, `sensor-failsafe` prohibits adaptive low PWM until three consecutive complete sensor samples succeed. If EC flags reassert or become unreadable, `ec-failsafe` prohibits adaptive fan writes while EC state is unverified. When the firmware full-on indicator is active, the controller leaves firmware-forced cooling in place instead of issuing a redundant manual full-PWM write. Otherwise it makes a best-effort maximum-cooling request.

### Curve and PWM validation

- PWM is an integer from `50` to `255`; fan-off and lower requests are intentionally prohibited.
- Curve temperatures must be finite and strictly increasing.
- PWM values must be finite whole numbers and non-decreasing.
- The final point must request `255` at or before 82°C.
- The controller linearly interpolates between points and clamps to the first/last PWM outside the curve's endpoint temperatures.
- The browser constrains dragged points for immediate feedback; the Python backend independently validates every saved curve.
- Custom profiles are named, stored in the JSON configuration and limited to 12 entries.

The live graph marker uses `control_temperatures.cpu_fan` or `control_temperatures.gpu_fan`, not the raw temperature card. It interpolates the currently displayed draft curve at that temperature. It separately shows the controller's actual PWM command because filters, slew limits, emergency mode and failsafe state can make that command differ from the curve's instantaneous target.

### RPM telemetry

The controller reads ASUS hwmon fan telemetry when present. These firmware tachometer values are not used in the control algorithm. On this model, `0` or `N/A` can coexist with physical fan movement and are not reliable fan-stall indicators. A nonzero RPM reading is not proof of effective cooling either. Supervised physical airflow and temperature checks remain necessary.

### Configuration, API and security

The persistent configuration is `/etc/fx505dt-fanctl/config.json`. It contains the active profile, built-in curve overrides, up to 12 custom profiles, dashboard settings and polling interval. The controller validates the file before use and writes updates atomically using a temporary file, `fsync` and `os.replace`.

The dashboard binds only to `127.0.0.1`. Mutating requests use a per-run token plus same-origin and Host checks. It is not designed for LAN/public exposure. Do not reverse-proxy the dashboard or change its bind address without a separate security review.

The dashboard uses a Python standard-library HTTP server and a client-side SVG editor. `/api/profiles` lists built-in/custom profile curves and the active/default profile. `/api/status` provides temperatures, control temperatures, PWM requests, telemetry and EC status. Profile changes and custom-profile writes use local POST endpoints with CSRF protection.

### Competing fan managers

The process detector checks common fan-control daemons, including `coolercontrold`, `fancontrol`, NBFC, `thinkfan` and `asusd`. Detection is conservative because a monitoring-only daemon may still be able to write fan channels. The controller refuses to share EC control; it never stops, disables or kills another application.

### Important paths

| Path | Purpose |
|---|---|
| `/usr/local/sbin/fx505dt-fanctl.py` | Controller and dashboard API |
| `/usr/local/bin/fx505dt-fanctl` | Command symlink |
| `/usr/share/fx505dt-fanctl/dashboard.html` | Dashboard page |
| `/etc/fx505dt-fanctl/config.json` | Saved profiles and curves |
| `/etc/systemd/system/fx505dt-fanctl.service` | systemd unit |
| `/usr/lib/systemd/system-sleep/95-fx505dt-fanctl` | Resume hook |
| `/run/fx505dt-fanctl/status.json` | Runtime status |
| `/var/log/fx505dt-fanctl/history.csv` | Local telemetry history |
| `/run/lock/fx505dt-fanctl.lock` | Single-instance lock |
| `/run/lock/fx505dt-fanctl.owned` | Indicates EC initialization began |

### Developer verification and release boundaries

Run from the project directory:

```bash
./verify-package.sh
```

The software-only verifier runs unit tests, Python compilation, shell syntax checks, JSON validation, dashboard JavaScript syntax, embedded/standalone dashboard equality, executable permissions, release-text checks and systemd unit verification when available.

These checks cannot confirm physical fan response. Before unattended operation, perform supervised testing on the exact supported laptop and BIOS, including both exhausts, temperature ramps, EC recovery, emergency behaviour, Ctrl+C shutdown and suspend/resume.

### Known limitations

- Only FX505DT / BIOS `.316` / Debian 13 is validated for live writes.
- CPU/GPU RPM telemetry may report `0` or `N/A` despite physical fan movement.
- Requested PWM is a command, not measured fan speed; the controller cannot guarantee a requested PWM maps to a particular RPM.
- BIOS/EC bit 6 can reassert asynchronously. Recovery detects and mitigates it but is not a proven permanent firmware fix.
- Kernel failure, ACPI failure, system hangs, power loss and physical fan failure are outside the controller's ability to guarantee safe cooling.

If physical airflow appears inadequate or temperatures rise abnormally, stop the workload and power the laptop down rather than relying on software telemetry.
