# PowerSupplyControl — Stage 3: verified output control

Python 3.12. Stages 1, 2 and 2.1 were tested by the owner on E3645A (COM35) and E3634A (COM37), 9600 baud, 8N2, DTR/DSR off. Stage 3 is tested on simulated devices; the new control commands have not yet been exercised on physical instruments.

## Update

Copy the updated src/ and tests/ directories and this README into the existing project; retain your .venv. No new packages are required. For a fresh project, create a Python 3.12 virtual environment and install requirements.txt.

Previous commands remain valid:

```powershell
python src/main.py --list
python src/main.py --port COM35 --remote
python src/main.py --port COM35 --remote --state --display
```

## Initial hardware acceptance

**Disconnect the external load from the output terminals before running these tests.** Check that the instruments are on the expected ports and that output is disabled. Use only the actual test instruments, not unknown equipment. Even when the setpoints are small, do not connect sensitive hardware during commissioning.

These commands change real instrument settings. Repeat on COM37 for the E3634A. Start by explicitly disabling output and reading the state:

```powershell
python src/main.py --port COM35 --remote --output off
python src/main.py --port COM35 --remote --state
```

Set both parameters while output is off. Stage 3 uses APPL to set the pair:

```powershell
python src/main.py --port COM35 --remote --set-voltage 1 --set-current 0.1
```

Individual settings:

```powershell
python src/main.py --port COM35 --remote --set-voltage 2
python src/main.py --port COM35 --remote --set-current 0.2
```

Test the range transitions (2 V / 0.2 A fits both nominal ranges):

```powershell
python src/main.py --port COM35 --remote --range HIGH
python src/main.py --port COM35 --remote --range LOW
```

If a range change changes a setpoint unexpectedly, the operation reports a verification error and does NOT automatically roll it back. Check actual state and manually choose the intended range and setpoints. Adjust to compatible values before attempting a range switch.

Negative test, no setting command should be sent:

```powershell
python src/main.py --port COM35 --remote --set-voltage 100
```

Only after completing the output-OFF tests, verify output enable on an unloaded bench supply at a low explicit setting. Start with 1 V / 0.1 A again:

```powershell
python src/main.py --port COM35 --remote --set-voltage 1 --set-current 0.1
python src/main.py --port COM35 --remote --output on --confirm-output-on --expect-voltage 1 --expect-current 0.1 --state
```

The output remains ON after the program closes because the program does not implicitly change the requested state at disconnect. Confirm on the front panel; immediately perform the OFF test:

```powershell
python src/main.py --port COM35 --remote --output off --state
```

Verify OFF on the front panel, and independently verify voltage if necessary. If communication is interrupted, software cannot guarantee that a command was executed or that the output is disabled. Use the physical controls, restore local control if needed, and check the terminals. This software is not an emergency stop or a substitute for hardware protections.

## Guarded control

- One control operation per invocation: one or both setpoints, a range switch, or output state.
- Setpoints and range may be changed only when OUTP? confirms OFF.
- New values must be finite, nonnegative and within the nominal selected range from the model registry; the extended programming limits are deliberately not used.
- Changing range requires the existing setpoints to fit the target range. No automatic clamp, range switch, reset, or output enable.
- After writing a command, query *OPC? and verify the requested state via appropriate queries. *OPC? alone is not confirmation of acceptance. No error queue or event register is cleared automatically.
- Setpoint readback tolerance uses one documented programming-resolution increment: E364xA 5 mV / 1 mA; E3632A 1 mV / 0.5 mA; E3633A 1 mV / 1 mA; E3634A 3 mV / 0.5 mA. These are NOT measured output accuracy tolerances. Actual readback must also remain within nominal limits; near the boundary a rounded value outside the limits is reported as a failure.
- Output ON requires explicit confirmation and expected voltage/current. The driver independently checks current setpoints, range and known fault flags before and after enabling. If enable fails after sending the command, it attempts a best-effort OFF, but this cannot be guaranteed after a lost connection.
- OFF can be sent without first obtaining a full state snapshot, but the port must still be successfully identified, and OFF is accepted only after readback. A failed communication is not proof of OFF.
- A failed setting write/readback can leave partial or changed settings; no blind retry or rollback. Inspect the actual state.
- Output and range are read at both ends of each snapshot; readings are sequential, not atomic. The physical controls and other clients must not concurrently change the instrument. Driver operations are serialized on one instance per instrument; persistent multi-device session management is not yet implemented.
- The --display flag retains the Stage 2.1 READING progress, and can be combined with --state or a control operation. It is a readback progress indicator, not authorization. The LOCAL command on disconnect and optional display cleanup are not independently verified.

## Automated tests

```powershell
python -m unittest discover -s tests -v
```

Expected: 55 tests, OK. They use simulated instruments/ports; no actual instrument is opened. Optional pytest: pip install -r requirements-dev.txt and python -m pytest -q.

## Documentation

The supplied Keysight manuals were used for SCPI commands, rated/programming ranges, condition register, *OPC? and programming resolution: E364xA User's and Service Guide (pp. 104–106, 111, 118–119, electrical specifications), E3633A/E3634A User's Guide (remote interface reference and p. 198), E3632A User's Guide (remote interface reference and p. 178). Other models inherit the applicable family driver, but only the two reference models have been physically tested in prior stages.

## Next steps

Acceptance testing of Stage 3 on reference instruments; then deliberately designed storage/preset handling (recall may restore output and protection settings), persistent device sessions, and PySide6 GUI.
