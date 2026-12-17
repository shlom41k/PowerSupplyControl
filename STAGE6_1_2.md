# PowerSupplyControl — Stage 6.1.2

Third GUI revision, following Stage 6.1.1. The old graph implementation stays
unchanged; synchronized graphs, logging and CSV viewer remain separate future stages.

## Run on Windows

Extract/update the project after backing up the previous revision. Keep the existing
.venv; requirements.txt has not changed.

```powershell
python.exe .\src\gui_main.py --demo
python.exe .\src\gui_main.py
```

The first command uses isolated simulated COM35/E3645A and COM37/E3634A transports
without real serial access. Close demo before launching the real GUI.

## Stage 6.1.2 changes

- Auto-refresh on connect is checked when the GUI launches and retains its current
  setting across explicit connections. Uncheck it before connecting any instrument
  with load or relay/trigger wiring attached. The toolbar displays a warning while
  auto-refresh is selected. Nothing probes or connects automatically at program launch.
- When connecting with auto-refresh selected, the per-device unloaded-bench checkbox
  is checked following successful initialization with output OFF. It remains
  independently controllable for each device. If auto-refresh is deselected, the
  checkbox is not automatically authorized; an already-ON output still prevents
  memory recall and clears authorization.
- Set remains available whenever setpoint modification is allowed, even with clean
  fields. Pressing it again after Recall sends the actual voltage/current command
  and verifies the values by readback, without toggling the output. Dirty-state
  protection, nominal range limits and busy/stale-state guards remain unchanged.
- Save and Recall form a closer group on the left (60/68 px), separated from
  Refresh configurations on the right.
- Disconnect confirmation has wider Yes/No buttons (110 px minimum), with No
  remaining the default. Other confirmations retain their previous behavior.

## Existing Stage 6.1.1 behavior

- HELLO WORLD is displayed for approximately one second. Say BEEP sends SYST:BEEP
  and shows BEEP for approximately one second if the display is enabled; if the
  display is OFF, the beep still executes without enabling the display.
- The Set button replaces Apply. Both voltage and current limit can be edited and
  explicitly applied when the output is ON or OFF. The driver validates nominal
  limits, checks that the observed output and range still match the request,
  checks faults/unknown condition for live changes, and verifies the values and
  unchanged output state/range afterward. If a live write fails verification,
  it makes a best-effort OFF request and reports an error. Neither normal live
  setpoint changes nor failed preconditions toggle the output. The existing CLI
  continues to require output OFF for setpoint changes.
- The large power button uses the actual confirmed status color: red = OFF
  (action label Output ON), green = ON (action label Output OFF), gray = unknown,
  orange = busy. There is no modal enable confirmation. The button click is the
  explicit enable request; setpoint/range/fault checks and readback remain.
  A busy progress marquee no longer appears for simple commands. The output ON
  driver returns its verified snapshot directly instead of repeating a complete
  read of the supply. Actual latency depends on serial and instrument response times;
  an ongoing command cannot be interrupted by the GUI power button.
- Recall and Refresh configurations do not open dialogs. Save retains the overwrite
  confirmation; saving is still disabled with output ON.
- Connection status has a Clear button. It removes completed error cards without
  stopping connections or cancelling active tasks. A new failure, including on the
  same COM port after reconnect, appears again.
- Extra 18 px separation after Settings groups Connect and Disconnect.

## Reading saved configurations on connection

**Important: recalls can restore a stored ON state and change protection, trigger and
relay settings. An immediately following OFF command does not guarantee absence of a
voltage pulse. Disconnect load AND external relay/trigger wiring before permitting
recall. Do not use the software as an emergency stop.**

1. Choose an available COM port.
2. **Auto-refresh on connect** is checked by default. Click Connect with this option
   checked only if the selected supply is physically unloaded and external relay/trigger
   wiring is disconnected. The option stays checked until manually unchecked; each
   subsequent Connect uses its current value. With the option off, no recall is
   initiated at connection.
3. The worker identifies the supply, reads state and, if output is OFF, recalls every
   slot (5 on E3645A, 3 on E3634A) before exposing a READY device. Each recall is
   immediately followed by OUTP OFF and readback. After a fully successful scan,
   the worker programs VOLT 0 and verifies the final voltage setpoint and OFF.
   The current limit, range, and other recalled settings remain those of the last
   slot. Memory itself is not overwritten.
4. The GUI displays the last observed values of the slots, not independent live
   queries of stored contents. If an instrument reports a slot or verification
   error, the scan stops; 0 V is only guaranteed as a confirmed setpoint after
   successful completion. Reconnect without auto-refresh if an uninitialized or
   problematic memory slot prevents initialization. Report the actual error for
   model-specific diagnostic handling.
5. Without the checkbox, connection is non-destructive and initially displays
   Unknown slot values. If the instrument is already ON, the automatic scan is
   skipped (no output or setpoint changes); a notice is displayed.
6. To use Recall or Refresh configurations manually, with output OFF, check
   **Load and relay/trigger wiring disconnected** on the selected device's
   Saved configurations panel. After a permitted auto-refresh it is automatically
   checked. Uncheck it before reconnecting load or wiring. Enabling the output
   clears that authorization; reconnecting uses the current auto-refresh selection. Refresh scans all slots and sets 0 V/OFF,
   while a single Recall applies that slot's setpoints and verifies OFF without
   resetting the voltage to zero.

Neither Disconnect nor Exit automatically switches the output OFF. An unsuccessful
write/readback or broken link is not proof of what is present at the terminals.

## Bench verification

Use both real models separately, then connected together, with outputs initially
OFF and loads and relay/trigger wiring disconnected. Compare actual instrument state
and GUI readings after each operation.

1. Verify HELLO WORLD and BEEP duration (approximately 1 s), physical beep, correct
   identification of selected device, other device unaffected.
2. Connect with Auto-refresh unchecked: no recall or automatic setpoint change.
   Reconnect with Auto-refresh checked; verify READING/LOADING progress and slot
   counts/values, final voltage setpoint 0 V and output OFF. Inspect range and
   current limit before use. Repeat for each instrument.
3. Set low, valid bench test values with output OFF. Toggle ON/OFF: no modal or
   marquee; red for OFF and green for ON, labels name next action. Verify actual
   output state on the instrument.
4. With output ON and no load, change voltage and current via Set; verify output
   stays ON and requested values are read back. Verify range change and memory
   Save/Recall/Refresh stay disabled. Test out-of-range entry refusal. Turn OFF.
5. Check unloaded-bench permission in Saved configurations. Recall an expendable
   known OFF slot (no dialog), verify values retained and output OFF; press Set again
   without editing the fields and verify successful write/readback. Refresh all
   slots (no dialog), verify 0 V programmed with OFF. Uncheck permission and check
   that recall/refresh are disabled.
6. Attempt a connection to a known unused or invalid port. Verify ERROR and Clear.
   Clear removes errors only, not healthy/actively connecting devices. Repeat failure
   on the same port and verify a new card appears.
7. Confirm Connect and Disconnect are visually separated from Settings.

## Automated tests

```powershell
python.exe -m unittest discover -s tests -v
```

116 tests passed in the development environment (including PySide6 offscreen UI
tests and simulator tests for both models). Physical equipment and Windows-specific
rendering and timing still require bench verification.

See STAGE6_1_1.md, STAGE6_1.md and earlier stage documents for the design history.
