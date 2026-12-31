<p align="center">
  <img src="./src/power_supply_control/resources/PowerSupplyControl.png" alt="PowerSupplyControl icon" width="100">
</p>


# Power Supply Control

**PowerSupplyControl** is a Windows desktop application for controlling Agilent / HP / Keysight and FNIRSI programmable DC power supplies and the Agilent 33250A function/arbitrary waveform generator via RS-232, Ethernet (SCPI) and USB (DPS-150 binary protocol).

One workspace provides independent instrument control, power-supply automation and measurement analysis, plus a calculated signal preview for the generator.

**Version:** 1.6.0 · **Platform:** Windows · **Python:** 3.14 (CI), 3.15 (optional local build)


## Main window

<div align="center">
  <img src="./data/main.png" alt="PowerSupplyControl main window with simulated instruments">
</div>

*Main window with simulated PSU and generator; waveform preview is calculated.*


## Main features

<details><summary><b><i>Instrument control:</i></b></summary>

- Connect multiple instruments independently, automatically identify their model and firmware, and retain custom device names and connection preferences.
- Adapt the control panel to the selected instrument. Set and read voltage/current limits, select available LOW / HIGH ranges, control the output and monitor measured voltage, current, power and CV / CC mode. Live V/I and output state are also shown in the Devices panel.
- E3648A: separate CH1 / CH2 cards, names, settings, OVP, CC timeout, measurements and graphs over one physical connection. Output and five memory slots are shared; a trip on either channel requests common OFF. Change setpoints, ranges and OVP with common OUTPUT OFF; disable Tracking and trigger coupling.
- Save, recall and refresh instrument configurations where supported. For SCPI sources with memory, full Refresh / Auto-refresh recalls slots and then verifies OUTPUT OFF and sets 0 V / 0.1 A without overwriting the slots. Auto-refresh is enabled by default and skipped if unsafe (output ON, protection trip or E3648A coupling/tracking).
- Configure RS-232 baud rate, framing, DTR/DSR, response timeout, SCPI/startup delays and FAST / SLOW polling. **Read error** consumes one SCPI error entry. Use **Say Hello** / **Say BEEP** where supported.
- Select Light or Dark theme; user preferences persist between launches.

</details>

<details><summary><b><i>FNIRSI DPS-150:</i></b></summary>

- Dedicated USB connection (115200 baud, 8N1, RTS/CTS) using the binary protocol, not SCPI. Identify the instrument automatically and configure response timeout and polling delay (100–10000 ms; default 500 ms).
- Set/read voltage and current limit, switch output, monitor measured V/I/P and regulation mode. Input voltage and temperature appear beside the output status indicator.
- Read and set hardware OVP, OCP, OPP, OTP and LVP thresholds. The driver validates actual dynamic limits and verifies writes by readback.
- Work with six instrument memory groups (M1–M6). **Refresh** reads all groups without recalling them or changing working settings; **Save** and **Recall** require OUTPUT OFF. Recall copies only V/I and does not enable the output. Optional group names are stored on the PC.
- Software CC protection is enabled by default with a 50 ms timeout. Confirmed enable/disable state and timeout persist per instrument (USB serial ID or COM endpoint fallback); demo and real settings are separate.
- Supports Output Profiles and Power Sequencing with other instrument families, including graph recording and verified shutdown.

Full control was tested with **FW V1.2 / DF V1.0**. Other firmware combinations are not assumed compatible; threshold writes, preset control and automated profiles are gated by the identified firmware.

</details>

<details><summary><b><i>Agilent 33250A function / arbitrary waveform generator:</i></b></summary>

- Connect via **Generator** → COM port. Dedicated, persisted RS-232 settings; tested configuration: 115200 baud, 8N1, DTR/DSR on the PC and Modem handshake on the instrument. Default port settle 800 ms, SCPI delay 100 ms, timeout 3 s and polling delay 500 ms.
- Select Sine, Square, Ramp, Pulse, Noise, DC or Arbitrary. Set frequency/period, amplitude/offset or high/low levels, applicable timing parameters, High Z / 50 Ω load, output, Sync and polarity. **Set/Get**, **Say BEEP** and **Read error**.
- **Signal mode:** Continuous, Burst (N Cycle/Gated), Linear/Log Sweep and internal/external AM, FM, FSK; trigger settings and BUS Trigger when applicable. Only compatible waveform/mode combinations are enabled.
- **Waveform preview** shows a calculated signal, not acquired output voltage. Built-in ARB previews are approximate; unknown stored samples have no invented curve.
- **Custom ARB:** edit samples or control points, import/export normalized sample CSV (2–65536 samples), then upload to VOLATILE. Replacing existing VOLATILE requires confirmation. Five built-in and named device-memory forms can be selected. ARB can also be used as the carrier in Burst, Sweep and modulation.
- **ARB memory:** four named nonvolatile slots; Copy… stores the active verified VOLATILE form under a new name; Delete removes only the selected named form with confirmation; Refresh reads the catalog. Built-ins cannot be deleted; existing names are not overwritten. Deletion is permanent and may invalidate a referencing saved configuration.
- **Saved configurations:** four hardware slots. Connect/Refresh read the catalog without recall. Set/Save/Recall require OUTPUT OFF; Recall may briefly energize the output, so disconnect load and signal/control wiring before confirming. Save a custom ARB under a persistent name before saving its configuration.
- Independent generator sessions coexist with PSU sessions. Polling reads the output flag; Get reads full settings. Generator output is not measured by this software, and Output Profiles/Power Sequencing remain PSU-only.

</details>

<details><summary><b><i>Output profiles:</i></b></summary>

- **Power Cycling:** repeat timed ON/OFF cycles at specified voltage and current limit, or run continuously until STOP.
- **Custom Profile:** up to 100 timed ON/OFF steps with individual voltage/current settings and an active-step voltage preview.
- Save/load portable JSON profiles in `profiles/`. Examples: [examples/output_profiles](./examples/output_profiles/).
- Monitor progress, elapsed/remaining time and cycle count; optionally record graphs.
- Reserve one physical instrument per profile without blocking unrelated sessions. Completion, STOP and detected faults request verified OFF; no automatic trip reset or change to hardware protection.

E3648A switches both channels together; changed V/I levels require an explicit OFF step. Other supported single-output supplies can use their live Set path. Durations are requested dwell times, not guaranteed pulse widths; actual timing includes communication and verification latency.

</details>

<details><summary><b><i>Power Sequencing:</i></b></summary>

- Run multi-device scenarios across RS-232, Ethernet and USB: SET V/I, OUTPUT ON/OFF, WAIT, WAIT CV and repeated or continuous cycles.
- **WAIT USER / Next step** holds the configured outputs until operator confirmation while monitoring and protection continue.
- Save portable JSON scenarios in `sequences/`, with logical source roles mapped to compatible instruments at load time. Example: [examples/power_sequences](./examples/power_sequences/).
- RUN requires confirmed OFF and ready participating instruments, explicit safety confirmation and fresh validation of the complete scenario. E3648A requires both channels configured before common ON.
- Completion, STOP or a detected fault requests OFF on all participating physical sources and reports unverified OFF explicitly. Unrelated instruments remain available.

**Record graphs** captures all participating channels on a common time axis. Each completed run is available in Offline recordings, including color-matched ON/OFF and protection events.

</details>

<details><summary><b><i>Graphs and offline analysis:</i></b></summary>

- Record voltage, current and calculated power independently per device/channel; display separate or combined graphs with synchronized time axes, zoom and time filters.
- **RUN**, **STOP**, **CLEAR** and automatic recording on OUTPUT ON. Collapsing Graphs does not stop acquisition.
- **Offline recordings:** reopen session recordings or CSV, overlay all participants of a Power Sequencing run on common graphs and select visible sources.
- Two independent cursors (A/B) snap to original samples; inspect signed time, voltage, current and power differences. Add, rename or remove labelled user markers.
- Export PNG or full-resolution CSV including automatic events and user annotations. Multi-device CSV stores all curves in one file; opening a saved file restores its markers. Legacy single-source CSV remains readable.

Peak-preserving display reduction is used for large live recordings; offline analysis and CSV export retain the available original measurements.

</details>

<details><summary><b><i>Protection:</i></b></summary>

- Read and configure supported hardware protection thresholds. SCPI auto-threshold calculation suggests values without automatically writing them.
- Software CC timeout monitors sustained CC (default 10 ms for SCPI sources, 50 ms for DPS-150). E3648A checks both channels independently and latches common OFF on either trip.
- N5700: configurable UNREGULATED (UNR) supervision with startup timeout (default 500 ms) and retry delay (20 ms); confirmed settings persist for a valid serial number.
- Latched **TRIPPED** status, recorded protection events and explicit reset before re-enabling. Clear hardware trips at the instrument.

> **Important:** Software protection is sampled, not an emergency stop or guaranteed hardware shutdown time. PSU SCPI memory Recall / Refresh (including auto-refresh), and generator Recall, may briefly energize the output; disconnect loads and external control wiring first. Final PSU 0 V / 0.1 A settings do not prevent such transients. Normal Disconnect and exit release manual instrument control **without automatically switching a manually enabled output OFF**. Active profiles/sequences request and verify OFF on shutdown, but communication failure can prevent confirmation. Always verify the physical output and use appropriate independent hardware protection.

Check loads, setpoints and protection before RUN. Saved profiles/scenarios do not contain connection addresses or safety confirmation and do not energize outputs when loaded.

</details>

<details><summary><b><i>Activity logging:</i></b></summary>

Daily JSONL files are stored in `logs/` beside the EXE (project root in source mode). Logging is independent of graph recording.

| Logging mode | Recorded data |
| --- | --- |
| **Events only** (default) | Connections, commands, state changes, protection events and errors. |
| **Standard** | Events plus periodic measurements (at most one measurement record per second per instrument/channel). |

Logging preferences persist; graph CSV exports contain the recorded measurement points.

</details>

## Supported instruments

| Series | Interface | Supported models | Bench-tested model |
| --- | --- | --- | --- |
| E364xA | RS-232 | E3640A–E3645A | **E3645A** |
| E364xA Dual | RS-232 | E3648A (two channels, shared output) | **E3648A** |
| E363xA | RS-232 | E3632A, E3633A, E3634A | **E3634A** |
| N5700 | Ethernet | N5741A–N5752A, N5761A–N5772A (24 models) | **N5767A** |
| FNIRSI DPS | USB | DPS-150 (FW V1.2 / DF V1.0) | **DPS-150** |
| Agilent function / ARB generator | RS-232 (Generator) | 33250A | **33250A** |

The listed bench-tested models were verified during development; other registered models have not been individually tested. Capabilities, ranges and memory slots depend on the model. N5700 uses raw TCP SCPI (port **5025** by default), with always-active hardware OVP, optional CC-trip OCP and no memory controls. UART remains reserved for future support.


<details><summary><b><i>Technology stack:</i></b></summary>

| Component | Version | Purpose |
| --- | --- | --- |
| Python | 3.14 / 3.15 | CI baseline 3.14; optional local 3.15 build |
| PySide6 | 6.12.1 | Desktop interface |
| PyQtGraph | 0.14.0 | Interactive charts |
| NumPy | 2.5.5 | Measurement storage and processing |
| pyserial | 3.5 | RS-232 and USB communication |
| Python socket | Standard library | Ethernet TCP communication |
| PyInstaller | 6.22.3 | Standalone executable build |

</details>


## Running from source

Use 64-bit Python 3.14 on Windows. Replace `<repository-url>` with the GitLab or GitHub clone URL and run in PowerShell:

```powershell
git clone <repository-url> PowerSupplyControl
cd PowerSupplyControl
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\src\gui_main.py
```

Reuse an existing compatible virtual environment if available. Choose RS-232, Ethernet, USB or Generator, select the COM port or enter the IP address, then click **Connect**.

<details><summary><b><i>RS-232 adapter compatibility:</i></b></summary>

For E3634A over a CH348L-based USB–RS-232 adapter, a 500 ms SCPI delay, 800 ms port settle time, 500 ms remote settle time, 10 s response timeout, 9600 8N2 and disabled DTR/DSR worked on the tested setup. These are not universal defaults. Other adapters may need no extra delay. Longer delays reduce polling and software protection responsiveness. See the diagnostic scripts in `examples/`.

</details>

### Demo mode

Try E3645A (COM35), E3634A (COM37), E3648A (COM39), N5767A (Ethernet) and DPS-150 (USB COM29) without opening real connections:

```powershell
.\.venv\Scripts\python.exe .\src\gui_main.py --demo
```

For an isolated 33250A simulator (no physical ports), use:

```powershell
.\.venv\Scripts\python.exe .\src\gui_main.py --generator-demo
```

For optional SCPI diagnostic logging with real generator connections, use `--generator-trace`.

## Building the desktop application

The build accepts Python 3.14 or 3.15 with compatible dependencies. GitLab CI and GitHub Actions use 3.14.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe .\build.py
```

The standalone executable is saved to:

```text
dist/PowerSupplyControl.exe
```

The target PC does not need Python. Use a writable application directory and install the appropriate USB driver if required. Both CI workflows run the tests, build the EXE and execute an isolated smoke test with RS-232, Ethernet and USB simulators and a synthetic 33250A panel/ARB memory snapshot.


CI configuration: `.gitlab-ci.yml` (GitLab) and `.github/workflows/build.yml` (GitHub). The GitHub workflow runs on pushes to `main` / `master`, tags or manual dispatch. Download the successful build from **Actions → workflow run → Artifacts** (28-day retention, subject to repository policy).


## Version history

See [CHANGELOG.md](./CHANGELOG.md) for release changes and development milestones.
