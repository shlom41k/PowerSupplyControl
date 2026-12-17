# PowerSupplyControl — Stage 6: first PySide6 desktop GUI

Stages 1–5 passed the user's actual bench tests on E3645A (COM35) and E3634A (COM37). Stage 6 adds a dark desktop interface on top of the same DeviceManager. Previous serial driver code, CLI entry points and worker architecture are unchanged. The GUI has automated offscreen/simulator tests; Windows and physical instrument behavior must still be checked.

## Installation / launch on Windows

Copy the new src/, tests/, README and requirements into the existing project. Keep the .venv. From the activated environment:

```powershell
python.exe -m pip install -r requirements.txt
python.exe .\src\gui_main.py --demo
```

The pinned PySide6 6.8.3 version was tested using Python 3.12. Demo mode uses isolated fake E3645A/COM35 and E3634A/COM37 transports and never enumerates or opens actual serial ports. The window clearly identifies itself as DEMO. Its data is simulated, and demo memory is recreated when the demo session is reopened. To connect real equipment, close demo and run:

```powershell
python.exe .\src\gui_main.py
```

Existing CLI commands (src/main.py / src/multi.py) remain available, but do not run another app against an occupied COM port. See STAGE3.md, STAGE4.md and STAGE5.md.

## Layout and behavior

- Toolbar: dropdown of currently available serial ports, Connect, Refresh ports, Disconnect, Settings. Port enumeration is repeated every 2.5 seconds without probing any instruments. Choose a known supply port. Connect explicitly authorizes the REMOTE/LOCAL session. Default serial parameters 9600, 8N2, DTR/DSR OFF, 3 s timeout; Settings allows changing baud, framing, timeout and flow control for new sessions. Display animation preference applies to new connections and future manual memory operations.
- Sidebar: Devices contains only successfully initialized READY sessions. Per-port connection/status cards display actual READING and LOADING milestones and progress percentages, cancellation and errors. Error sessions are not treated as connected; explicitly reconnect after cleanup. E3634A exposes slot numbers only; there is no LOADING during memory listing.
- Details: model, manufacturer, port, framing, firmware, actual measured voltage/current, calculated (sequential measurements) power, regulation mode, actual output/range, confirmed setpoints, range limits, faults. The GUI uses a 75 ms timer to observe immutable snapshots; serial I/O remains in independent workers. A measurement older than 10 s or during a command is not represented as current. Last historical samples remain visible on the graph only.
- Output settings: type voltage and current limit, then Apply. The inputs are not overwritten by polling while edited. Revert restores the latest observed values. Changing selection drops uncommitted edits without sending them. LOW/HIGH buttons explicitly submit a range command, highlighted only after readback. Apply, range changes, Save and Recall require output confirmed OFF. Output ON requires explicit confirmation of model, port, range and actual setpoints; it is disabled while edits are pending. Commands retain the Stage 3 driver-side guards and readback verification. Output OFF remains available for an idle READY session even if its sample is stale; GUI OFF is not an emergency stop and cannot interrupt an active serial operation.
- Saved configurations: select a slot (five for E3645A, three for E3634A); names where supported. Save explicitly overwrites the chosen slot, asking for confirmation. Recall actually applies the selected state and immediately requests OFF; it is guarded by explicit unloaded-bench confirmation. Refresh names only on E364xA. Stored setpoints cannot be read independently, so neither initial connection nor Refresh names automatically applies any stored configuration. An unnamed slot is not necessarily empty.
- Live monitoring: per-session 60-second rolling display of observed voltage and current, separately scaled axes, timestamps and sample number. No fake measurements or smoothing in real mode. History is in RAM and starts anew on reconnect and application restart. The plot skips missing/long-gap segments; samples from every active session are collected even when another device is selected.
- Disconnect/close: explicit confirmation, request cleanup without blocking the Qt event loop, wait for workers to complete or time out, release ports and return healthy recognized devices to LOCAL. **Neither disconnect nor exit automatically turns off an output.** With a broken communication link actual output and control mode are unknown. No auto-reconnect, deferred command replay or forced termination.

## Practical bench checklist

Start without electrical loads and with both outputs OFF. Physically disconnect external relay/trigger wiring before any recall. Use expendable memory slots only.

1. Launch real GUI. Verify port dropdown displays COM35/COM37 and connection settings match the verified instruments. Connect COM35; observe READING and LOADING on its display / GUI progress. Connect COM37; observe READING (no LOADING for listing known slot numbers). Devices contains both only after initialization. The occupied ports are excluded from the selector.
2. Switch between Devices entries. Confirm model, actual setpoints, range, output, regulation mode, volt/current readings and memory slot counts. The sample number and graph should continue updating independently for both devices.
3. Edit COM35 setpoints (e.g. 1 V, 0.1 A) without pressing Apply. Wait a few polls; confirm edits remain and hardware doesn't change. Apply, then check actual values. Repeat independently on COM37 (e.g. 2 V, 0.2 A). Test an out-of-range entry; command is refused. Revert restores the confirmed values.
4. Change LOW/HIGH with output OFF and setpoints suitable for both ranges. Confirm only selected instrument changes and displayed max values update. For unloaded testing, if you intentionally switch ON, verify the device/rating confirmation and then switch OFF. Range/settings/save/recall are disabled while the output is ON; OFF remains available when idle.
5. Memory: choose an expendable slot, save a known output-OFF configuration, change the setpoints, recall that same test slot. Verify restored values and output OFF. **Recall can briefly energize arbitrary saved configurations and alter protection, relay and trigger settings. Even an immediate OFF command cannot guarantee absence of a pulse; physically disconnect the load and relay/trigger wiring.** Never auto-scan unknown saved states. The final recalled settings remain active.
6. Disconnect COM35. Confirm it returns to LOCAL, is removed from Devices and becomes selectable again (once its worker exits). COM37 must continue polling. Reconnect COM35; initial progress restarts and its graph begins a new history.
7. Optional failure test: with both outputs physically OFF, disconnect only the COM35 communication cable. After timeout, show ERROR for COM35, no stale live values or active control panel, COM37 remains available. Independently verify output/control mode at the instrument. Restore cable, explicitly reconnect on its actual port. 
8. Close application and confirm. Healthy sessions return to LOCAL; verify actual output directly on the instruments and that both ports can be opened by the previous CLI after exit.

## Tests

```powershell
python.exe -m unittest discover -s tests -v
```

99 automated tests: 89 from previous stages plus 10 GUI tests. The GUI tests use Qt's offscreen platform and isolated demo transports; they are skipped if PySide6 is not installed. All ran successfully in the development environment with PySide6 6.8.3. Actual Windows styling, port enumeration and bench interactions remain to be verified by the user.

## Files

- src/gui_main.py — desktop entry point, --demo switch.
- src/power_supply_control/gui/window.py — widgets, session and future observation, explicit confirmations, non-blocking shutdown.
- src/power_supply_control/gui/plot.py — Qt-native, gap-aware measurement traces (no additional plotting-library dependency).
- src/power_supply_control/gui/demo.py — independent simulated transport (never used in normal mode).
- src/power_supply_control/gui/theme.py — explicit dark styling.
- tests/test_gui.py — ten offscreen GUI tests.

## Future iterations

After physical GUI testing, refine layout, plot controls and saved configuration handling based on user feedback. No persistent recording, graph export, application-side configuration library or EXE build in Stage 6 yet.
