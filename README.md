<p align="center">
  <img src="./src/power_supply_control/resources/PowerSupplyControl.png" alt="PowerSupplyControl icon" width="100">
</p>

# Power Supply Control

**PowerSupplyControl** is a Windows desktop application for controlling, monitoring and recording data from Agilent / HP / Keysight programmable DC power supplies over RS-232 and Ethernet (SCPI).

It provides a single workspace for multiple instruments, making it convenient to set up laboratory measurements, observe the behavior of a device under test and analyze voltage, current and power over time.

**Version:** 1.1.0 · **Platform:** Windows · **Python:** 3.14

## Main window

<p align="center">
  <img src="./data/main.png" alt="PowerSupplyControl main window" width="100%">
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
- Save, recall and refresh instrument memory configurations, including last observed voltage, current limit and range. Identify a physical instrument using **Say Hello** or **Say BEEP**, where supported.
- Configure FAST / SLOW polling and the delay between polls. Actual measurement intervals depend on communication latency and instrument response times.
- Choose between Light and Dark themes with persistent interface preferences.

### Graphs and offline analysis

- Record voltage, current and calculated power independently for each instrument.
- Display any combination of the three curves with a shared time axis, synchronized cursors and time-range filters.
- Control recording using **RUN**, **STOP** and **CLEAR**. Enabling the output starts recording automatically if it is not already running.
- Collapse the Graphs panel without stopping acquisition or recording.
- View protection event markers and export graphs to PNG or original measurement data to CSV.
- Open previously saved CSV files or session recordings in **Offline recordings**. Display curves separately or together, adjust their Y-axis scales independently and inspect original samples with crosshair cursors.

The main window uses peak-preserving display reduction for large recordings, while offline analysis and CSV export retain the full available measurement resolution.

### Protection

- Read and configure hardware overvoltage (OVP) and overcurrent (OCP) protection where supported by the instrument.
- Suggest protection thresholds from output setpoints without automatically writing them to the instrument.
- Monitor sustained CC operation using configurable software CC timeout protection.
- For N5700 instruments, configure software UNREGULATED (UNR) protection, including a startup retry timeout (500 ms by default) and retry delay (20 ms by default). Confirmed UNR settings are retained for instruments with a valid serial number.
- Display a latched **TRIPPED** state, record detected protection events and require an explicit reset before re-enabling the output. N5700 hardware trips must be cleared at the instrument.

> **Important:** Software protection is sampled through serial or network communication; it is not an emergency stop or a guaranteed hardware shutdown mechanism. Memory Recall / Refresh, including auto-refresh on connection, may briefly energize the output. Disconnect the load and external control wiring before recalling configurations. Normal Disconnect and application exit return the instrument to LOCAL **without automatically switching its output OFF**. Always verify the instrument state and use appropriate independent hardware protection.

### Activity logging

Logging is independent of graph recording. By default, the application creates or appends to a daily JSONL file in the `logs/` directory beside the EXE (or in the project root when running from source).

| Logging mode | Recorded data |
| --- | --- |
| **Events only** (default) | Connection, commands, observed state changes, protection events and errors. |
| **Standard** | All events plus periodic measurements, limited to at most one measurement record per second per instrument. |

Both logging preferences are retained between launches. Graph CSV export is separate from the JSONL activity journal and includes all recorded measurement points.

## Supported instruments

| Series | Interface | Models in the device registry | Bench-tested model |
| --- | --- | --- | --- |
| E364xA | RS-232 | E3640A, E3641A, E3642A, E3643A, E3644A, E3645A | **E3645A** |
| E363xA | RS-232 | E3632A, E3633A, E3634A | **E3634A** |
| N5700 | Ethernet | N5741A–N5752A, N5761A–N5772A (24 models) | **N5767A** |

The E3645A, E3634A and N5767A have been tested on real hardware. Other listed models are included in the registry but have not been individually validated on the bench. Available ranges, memory slots and protection features depend on the model. N5700 instruments use raw TCP SCPI (default port **5025**) and are available in the normal launch mode. Hardware OVP is always active on N5700, OCP trips on CC operation when enabled, and instrument memory controls are not available for this series. UART is reserved for future support.

## Technology stack

| Component | Version | Purpose |
| --- | --- | --- |
| Python | 3.14 | Application runtime (tested with 3.14.2) |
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

### Demo mode

Try the interface using simulated RS-232 and Ethernet instruments, without connecting a physical power supply:

```powershell
.\.venv\Scripts\python.exe .\src\gui_main.py --demo
```

## Building the desktop application

From the project root, install the build dependencies and run the universal build script:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe .\build.py
```

The resulting standalone Windows executable is saved to:

```text
dist/PowerSupplyControl.exe
```

The target computer does not need Python installed. Use a writable application directory for daily logging and install the appropriate USB-to-serial adapter driver if required.

The project also includes a GitLab CI configuration for automated tests, Windows EXE builds and a packaged application smoke test with simulated RS-232 and Ethernet instruments.

## Version history

See [CHANGELOG.md](./CHANGELOG.md) for release changes and development milestones.
