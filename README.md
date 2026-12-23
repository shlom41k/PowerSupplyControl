<p align="center">
  <img src="./src/power_supply_control/resources/PowerSupplyControl.png" alt="PowerSupplyControl icon" width="100">
</p>

# Power Supply Control

**PowerSupplyControl** is a Windows desktop application for controlling, monitoring and recording data from Agilent / HP / Keysight programmable DC power supplies over RS-232 and Ethernet (SCPI).

It provides a single workspace for multiple instruments, making it convenient to set up laboratory measurements, observe the behavior of a device under test and analyze voltage, current and power over time.

**Version:** 1.3.2 · **Platform:** Windows · **Python:** 3.14 (CI), 3.15 (optional local build)

## Main window

<p align="center">
  <img src="./data/main.png" alt="PowerSupplyControl main window"">
</p>

## Main features

### Instrument control

- Connect to multiple power supplies through independent RS-232 (COM port) or Ethernet (IP address and TCP port) sessions.
- Automatically identify supported instruments on connection and display their model, firmware and connection parameters.
- Assign custom instrument names and retain them between launches.
- Automatically adapt the control panel to the instrument capabilities. Selecting a device also selects its connection interface; the last Ethernet IP address and port are retained.
- Set and read voltage and current limit, select LOW / HIGH output ranges where supported, and control the output state.
- Monitor measured voltage, current, calculated power and CV / CC regulation mode in real time.
- View live measurements and output indicators for all connected instruments in the Devices panel.
- Multi-channel E3648A: one physical connection, separate CH1 / CH2 cards and optional channel names. Voltage/current limits, range, OVP, CC timeout, measurements and graphs are independent per channel.
- E3648A output control and instrument memory are shared. Enabling the output energizes both channels; disabling it or a detected protection trip requests common OFF and checks the readback. Setpoints, ranges and OVP can be changed only with the common output OFF; Tracking and trigger coupling must be disabled.
- Save, recall and refresh instrument memory configurations, including last observed voltage, current limit and range. E3648A uses five shared slots and displays the selected channel's saved values. After a successful full Refresh or Auto-refresh on connect, voltage and current limit are set to 0 V and 0.1 A on all channels, with output OFF verified; saved slots are not overwritten.
- Auto-refresh on connect is enabled by default. It is skipped when the output is already ON or protection is tripped (also when E3648A tracking/coupling is enabled). Uncheck it to list slot metadata only, without recalling stored states. Identify a physical instrument using **Say Hello** or **Say BEEP**, where supported; E3648A Say Hello requires OUTPUT OFF.
- Configure FAST / SLOW polling and the delay between polls. Actual measurement intervals depend on communication latency and instrument response times.
- Configure per-COM-port baud rate, framing, DTR/DSR flow control, response timeout and startup/SCPI delays in grouped **Connection**, **SCPI communication** and **State polling** settings. Added delays default to zero; saved link settings apply to new connections.
- **Read error** reads one entry from the instrument's SCPI error queue and displays its code/message without clearing the remaining queue.
- Choose between Light and Dark themes with persistent interface preferences.

### Output profiles

- **Power Cycling:** repeat ON/OFF cycles with configurable voltage, current limit, ON/OFF times and cycle count, or run continuously until STOP.
- **Custom Profile:** build up to 100 timed ON/OFF steps, with independent voltage and current settings for each available channel. The voltage preview highlights the currently executing step.
- Save and load portable JSON profiles using **Save** and **Load**. The default folder is `profiles/` beside the EXE (project root in source mode). Examples: [examples/output_profiles](./examples/output_profiles/).
- Monitor progress, elapsed time, estimated remaining time and completed cycles. Optionally record graphs during execution; profile events are written to the activity log when enabled.
- Reserve the selected physical device while a profile runs, keeping unrelated instruments available. Completion, STOP and detected faults request verified OUTPUT OFF; an unsuccessful OFF verification is reported explicitly. The profile does not automatically reset trips or change hardware protection thresholds.

One physical instrument can run a profile at a time. E3648A switches both channels together; changed V/I levels require an explicit OFF step between ON levels, including across cycle boundaries. Other supported single-output instruments can use their existing live Set path. Durations are requested dwell times, not guaranteed pulse widths: actual timing includes SCPI communication, verification and instrument latency. The preview shows commanded voltage, not measured voltage. Multi-device Power Sequencing is future work.

Review load and hardware protection settings before RUN. A saved profile does not include connection addresses, protection thresholds or safety confirmation, and loading it does not change the instrument output.

### Graphs and offline analysis

- Record voltage, current and calculated power independently for each instrument or channel.
- Display any combination of the three curves with a shared time axis, synchronized cursors and time-range filters.
- Control recording using **RUN**, **STOP** and **CLEAR**. Enabling the output starts recording automatically for the selected instrument or channel if it is not already running.
- Collapse the Graphs panel without stopping acquisition or recording.
- View protection event markers and export graphs to PNG or original measurement data to CSV.
- Open previously saved CSV files or session recordings in **Offline recordings**. Display curves separately or together, adjust their Y-axis scales independently and inspect original samples with crosshair cursors.
- Offline **Cursor A / Cursor B** independently snap to real measurements. The signed B−A differences include time, voltage, current and power; selections remain fixed during zoom, filtering and display-mode changes.
- Offline **Add marker** places a labelled point on a selected signal; **Markers…** lets you rename or delete it. Labels support Unicode and are included in PNG exports. Markers are held in the current offline view, not in the CSV, and are cleared when the source changes or the viewer closes.

The main window uses peak-preserving display reduction for large recordings, while offline analysis and CSV export retain the full available measurement resolution.

### Protection

- Read and configure hardware overvoltage (OVP) and overcurrent (OCP) protection where supported by the instrument.
- Suggest protection thresholds from output setpoints without automatically writing them to the instrument.
- Monitor sustained CC operation using configurable software CC timeout protection (10 ms by default). E3648A monitors each channel independently; a trip affecting either channel latches both and includes its channel in the reason.
- For N5700 instruments, configure software UNREGULATED (UNR) protection, including a startup retry timeout (500 ms by default) and retry delay (20 ms by default). Confirmed UNR settings are retained for instruments with a valid serial number.
- Display a latched **TRIPPED** state, record detected protection events and require an explicit reset before re-enabling the output. N5700 hardware trips must be cleared at the instrument.

> **Important:** Software protection is sampled through serial or network communication; it is not an emergency stop or a guaranteed hardware shutdown mechanism. Memory Recall / Refresh, including auto-refresh on connection, may briefly energize the output. Disconnect all loads and external control wiring before recalling configurations; the final 0 V / 0.1 A setpoints cannot prevent a transient during Recall. Normal Disconnect and application exit return the instrument to LOCAL **without automatically switching its output OFF**. Always verify the instrument state and use appropriate independent hardware protection.

### Activity logging

Logging is independent of graph recording. By default, the application creates or appends to a daily JSONL file in the `logs/` directory beside the EXE (or in the project root when running from source).

| Logging mode | Recorded data |
| --- | --- |
| **Events only** (default) | Connection, commands, observed state changes, protection events and errors. |
| **Standard** | All events plus periodic measurements, limited to at most one measurement record per second per instrument or channel. |

Both logging preferences are retained between launches. Graph CSV export is separate from the JSONL activity journal and includes all recorded measurement points.

## Supported instruments

| Series | Interface | Models in the device registry | Bench-tested model |
| --- | --- | --- | --- |
| E364xA | RS-232 | E3640A, E3641A, E3642A, E3643A, E3644A, E3645A | **E3645A** |
| E364xA Dual | RS-232 | E3648A (two channels, shared output) | **E3648A** |
| E363xA | RS-232 | E3632A, E3633A, E3634A | **E3634A** |
| N5700 | Ethernet | N5741A–N5752A, N5761A–N5772A (24 models) | **N5767A** |

The E3645A, E3634A and N5767A were bench-tested in previous releases; E3648A was bench-tested through the 1.2 development stages including Stage 5.2. Other dual-output E364xA models are not enabled. Other listed models are included in the registry but have not been individually validated on the bench. Available ranges, memory slots and protection features depend on the model. N5700 instruments use raw TCP SCPI (default port **5025**) and are available in the normal launch mode. Hardware OVP is always active on N5700, OCP trips on CC operation when enabled, and instrument memory controls are not available for this series. UART is reserved for future support.

## Technology stack

| Component | Version | Purpose |
| --- | --- | --- |
| Python | 3.14 / 3.15 | CI baseline 3.14 (tested with 3.14.2 in previous releases); optional local 3.15 build |
| PySide6 | 6.12.1 | Desktop interface |
| PyQtGraph | 0.14.0 | Interactive charts |
| NumPy | 2.5.5 | Measurement storage and processing |
| pyserial | 3.5 | Serial communication |
| Python socket | Standard library | Ethernet TCP communication |
| PyInstaller | 6.22.3 | Standalone executable build |

## Running from source

Use 64-bit Python 3.14 on Windows. Replace `<repository-url>` with the GitLab clone URL and run these commands in PowerShell:

```powershell
git clone <repository-url> PowerSupplyControl
cd PowerSupplyControl
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Launch the application:

```powershell
.\.venv\Scripts\python.exe .\src\gui_main.py
```

If you already have a Python 3.14 virtual environment, reuse it. Choose RS-232 or Ethernet in the connection panel, select a COM port or enter the IP address, and click **Connect**.

### RS-232 adapter compatibility

For E3634A with a CH348L-based USB–RS-232 adapter, the owner verified
500 ms SCPI command delay (250 ms did not work), 800 ms port settle,
500 ms remote settle, 10 s response timeout, 9600 8N2, with DTR/DSR
disabled. These are setup-specific settings, not model-wide defaults.
For other adapters, retain the normal zero added delays if communication is
stable. Longer delays increase actual polling and software-protection latency.
The diagnostic scripts in `examples/` can help isolate connection and Refresh
issues; Refresh requires unloaded outputs and disconnected external wiring.

### Demo mode

Try the interface using simulated E3645A (COM35), E3634A (COM37), E3648A (COM39), and N5767A (Ethernet), without connecting a physical power supply:

```powershell
.\.venv\Scripts\python.exe .\src\gui_main.py --demo
```

## Building the desktop application

From the project root, install the build dependencies and run the universal build script. It accepts Python 3.14 or 3.15; use 3.14 for the established CI baseline. Python 3.15 requires compatible packages and is not the CI-tested baseline.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe .\build.py
```

The resulting standalone Windows executable is saved to:

```text
dist/PowerSupplyControl.exe
```

The target computer does not need Python installed. Use a writable application directory for daily logging and local profiles, and install the appropriate USB-to-serial adapter driver if required.

The project also includes a GitLab CI configuration for automated tests, Windows EXE builds and a packaged application smoke test with simulated single-output RS-232, dual-output RS-232 and Ethernet instruments.

## Version history

See [CHANGELOG.md](./CHANGELOG.md) for release changes and development milestones.
