# PowerSupplyControl — Stage 6.1: GUI refinements and configuration inspection

Stage 6.1 implements the first round of user feedback on the PySide6 desktop interface.
The previous identification, SCPI safety guards, worker architecture, transport and CLI
entry points are retained. New memory observations and identification commands run in
the same per-device worker as other instrument commands.

## Windows installation and launch

Extract the complete project to a new folder, or update the existing project after
making a backup. Keep the existing .venv when updating. No new dependencies are required.

```powershell
python.exe -m pip install -r requirements.txt
python.exe .\src\gui_main.py --demo
```

Demo mode uses isolated simulated COM35/E3645A and COM37/E3634A instruments. It does
not enumerate or open actual serial ports. To use actual hardware:

```powershell
python.exe .\src\gui_main.py
```

Do not run the CLI and desktop app against the same serial port.

## Stage 6.1 changes

- Port toolbar: dropdown, Refresh, Settings, Connect, Disconnect.
- Connection settings: wider dialog, OK/Cancel beside the display-animation checkbox.
- Device cards: prominent bold model name and large status indicator: green ON, red OFF,
  orange busy, gray unknown. Text is retained alongside the color indication.
- Device header: model, elided metadata (full tooltip), Say Hello, Say BEEP and status badge
  on one line. Each operation applies to the selected device only.
- Output settings and saved configurations are above four equally spaced measurement
  cards. Measured voltage, measured current and calculated power display three decimal
  places; raw values retain full precision. Smaller window widths stack the settings
  blocks while the measurement cards remain on one row.
- Compact voltage and current input fields, Apply; one prominent tall Output ON/OFF
  action button at far right. Its label is the action, and the device/header indicators
  show the observed state. No Revert button or action. Edits do not overwrite live
  setpoints until Apply; retype to correct them. Selecting another device discards edits.
- Output ON still requires a confirmation showing the target and setpoints. Output OFF
  is permitted for an idle session even with an old sample, but enabling is not.
  Apply, range changes, memory operations and Save are blocked while output is ON.
  Actions wait for worker/driver verification; this is not an emergency stop.
- Saved configurations: names where supported, last observed voltage / current, then
  range in a subdued color. Initially values are Unknown; connection never recalls
  memory. Save and Recall populate observations for one slot. Refresh configurations
  explicitly recalls every slot (five on E3645A, three on E3634A), verifies OFF and
  reads current setpoints after each; it also refreshes supported names. Cache is
  session-local and records last observation, not independent readback of stored
  memory; external edits may invalidate it. Reconnect clears the cache.
- Say Hello displays HELLO WORLD for about three seconds then clears the text if the
  instrument display is enabled. It does not turn on a disabled display. Say BEEP
  sends the legacy instrument beep command. Neither alters the output; their effects
  on physical hardware must be checked by the operator.

## Critical recall behavior

**Any recall (including Refresh configurations) can briefly energize an output and
change protection, relay and trigger settings. Software cannot eliminate this risk.**
Only perform recalls with the load and external relay/trigger wiring physically
disconnected. The confirmation dialog requires explicit authorization for this.
Every recall checks that output is OFF before writing the recall command, sends
OUTP OFF immediately after it, then checks the actual state. If OFF cannot be
confirmed, no further slots are recalled. The instrument may still be energized if
it fails to accept the OFF command or the communication link is lost.

Save requires output verified OFF and explicit overwrite approval. A configuration
saved from the app is not independently readable; displayed values reflect the
verified active configuration at Save. Other tools or front-panel saves may differ.
After Refresh configurations the settings from the final recalled slot are active;
the original configuration is NOT automatically restored. Confirm the intended
range, limits and other instrument settings before reconnecting equipment.
Neither closing the program nor disconnecting automatically switches the output OFF.

## Practical bench checklist

Start with both outputs OFF, no load, and external relay/trigger wiring disconnected.
Use expendable memory slots; protect valuable saved configurations.
1. Launch demo and verify layout at your normal screen resolution and DPI. Verify
   order of COM controls and wider settings dialog.
2. Connect both real instruments. Observe READING and (names only on E3645A) LOADING.
   Initial saved values must be Unknown; no automatic recall. Check bold device name,
   status circle, metadata alignment and four measurement cards in one row.
3. Edit voltage/current, apply settings, and change LOW/HIGH with output OFF.
   Enter invalid values and confirm refusal; retype valid inputs. Check three decimals.
4. For an intentional unloaded output-ON test, verify the enable confirmation and
   observe the red/green status transitions. The large button must show the available
   action; memory/settings must be disabled while the output is ON. Turn output OFF.
5. Save an expendable OFF configuration, verify the displayed values and range, change
   setpoints, then recall it. Check restored setpoints and actual OFF.
6. With all loads AND external relay/trigger wiring disconnected, cancel one Refresh
   configurations confirmation and verify it does nothing. Then authorize refresh.
   Verify orange busy state, progress, slot values (5/3), OFF after completion,
   and that the final slot's settings remain active. Switching selected devices
   while busy must not retarget the operation. A previously saved ON state can
   briefly energize the terminals during recall; do not connect a load for this test.
7. Select each device in turn and test Say Hello, then Say BEEP. Only that device
   should respond. The other device should continue normal monitoring.
8. Disconnect/reconnect each instrument; observations reset to Unknown. On exit check
   both instruments return to LOCAL and independently verify the actual output.

## Tests

```powershell
python.exe -m unittest discover -s tests -v
```

106 automated tests including offscreen PySide6 GUI tests and simulator regression
coverage for both model families, refusal without confirmation, OFF verification,
failed-recall interruption, per-session memory observations and identification actions.
Actual instruments and Windows display scaling still require user tests.

## Next stages

The existing Stage 6 live monitoring plot is intentionally unchanged (60-second rolling
voltage/current view for the selected device). Stage 6.2 will add the requested
three synchronized graphs, independent capture controls, time filters, cursor and PNG/CSV
exports. Stage 6.3 will add separate instrument/command logging; Stage 6.4 will add a
viewer for graph CSV files. See STAGE6.md for the previous GUI baseline, STAGE3.md,
STAGE4.md and STAGE5.md for previous driver/CLI details.
