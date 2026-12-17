# PowerSupplyControl — Stage 4: instrument memory

Python 3.12. Stages 1–3 were accepted on real E3645A (COM35) and E3634A (COM37), without external load. Stage 4 memory operations have passed simulated tests only. Previous command-line operations and the READING progress remain available; see STAGE3.md. No new dependencies.

## Critical distinction: list versus actual recall

Both instrument families save full operational state, including OUTP, trigger and relay settings, and voltage protection (the E363xA also stores current protection). The E364xA supports MEM:STAT:NAME? N, which only tells the location's name, not the voltage/current, saved output, or occupancy. E3632A/E3633A/E3634A have no documented non-destructive query of memory content/name. Therefore:
- Ordinary connection never sends *RCL.
- Read-only memory list shows available location numbers; names are queried only for E364xA. Unnamed does not mean empty, and stored settings are UNKNOWN.
- Save and recall are explicit operations with separate acknowledgment flags. Save overwrites the specified slot. The saved output must be OFF, but recall of any arbitrary state can enable the output, including a short pulse before OFF is sent, and can restore protection/relay/trigger parameters. No software timing guarantee is possible.
- Recall requires the load and any external relay/trigger wiring to be physically disconnected, output confirmed OFF, and explicit authorization. Do not use the recall option while connected to test articles or other potentially affected apparatus.
- Each recall sends *RCL N and immediately OUTP OFF, waits for completion, confirms output OFF and reads the actual state. If communication fails, software cannot guarantee output OFF. Check front-panel controls/terminals and protections manually. No automatic rollback of settings or reset, and the last recalled settings remain in the instrument; other stored protection/relay/trigger settings may remain altered. The displayed output is the observed state after requesting OFF, not the saved output state.
- Memory writes explicitly query SYST:ERR? before and after. Each query removes one error queue entry; a nonzero entry is displayed and stops the operation. No queue clear is performed. *OPC? indicates completion, not independent verification of memory contents. SAVE with no reported SCPI error is confirmed only by actual later recall.
- A failed multi-slot recall stops further recall; no rollback; previously recalled settings or partial changes can remain. No auto scan, cache or guessed slot content is created at connection.

## Windows / PyCharm update

Copy updated src/ and tests/ and documentation into your existing project. Keep your .venv. Or create Python 3.12 venv and install requirements.txt.

### 1. List

```powershell
python src/main.py --port COM35 --remote --memory --display
python src/main.py --port COM37 --remote --memory --display
```

E3645A: five slot numbers, names if assigned, and UNKNOWN for full saved configuration. LOADING progresses while actual name queries complete. E3634A: three slot numbers, names unavailable, contents UNKNOWN; no fake progress.

### 2. SAVE and RECALL an intentionally expendable test slot (unloaded bench only)

Choose a slot you can overwrite; an unnamed slot may contain valuable settings. Example: slot 5 (COM35), or slot 3 (COM37). Use actual slot numbers approved for overwriting. Do not restore unknown pre-existing configurations in initial tests. Ensure all external load/relay/trigger connections are physically disconnected.

```powershell
python src/main.py --port COM35 --remote --output off
python src/main.py --port COM35 --remote --set-voltage 1 --set-current 0.1
python src/main.py --port COM35 --remote --save-slot 5 --confirm-overwrite
python src/main.py --port COM35 --remote --set-voltage 2 --set-current 0.2
python src/main.py --port COM35 --remote --recall-slot 5 --confirm-unloaded --display
```

Expected after successful recall: observed state 1 V / 0.1 A, original saved range, output OFF. Verify front panel and protection settings independently. For COM37, repeat with slot 3, if expendable. Both SAVE and RECALL require OUTP OFF at start. The final instrument remains in recalled configuration, not the temporary 2 V setting. Display animations may be interrupted by recall because a state can restore display settings; if the display is off it is not forcibly turned on.

### 3. Multiple selected recalls (optional)

Only after single-slot acceptance, and only for known test slots created and saved with output OFF, you can explicitly recall two or more slots in order. For example, if 4 and 5 are both prepared test slots on E3645A:

```powershell
python src/main.py --port COM35 --remote --recall-slot 4 5 --confirm-unloaded --display
```

This is a sequence of actual memory recalls, not a harmless read. It requests OFF immediately after each recall, and exits leaving last recalled settings. Disconnect loads and relay/trigger wiring as above. Never schedule or perform this automatically at connection. The console reports observed post-recall values only when the operation completes. LOADING and progress events correspond to real completed operations.

## Implementation notes

- drivers/base.py: MemorySlotInfo data model and memory driver interfaces
- drivers/keysight_scpi.py: slot validation, name query, authorized SAVE/RECALL, SCPI error queue handling
- memory.py: list and explicit recall orchestration
- progress.py: immutable MemoryProgress events (shared percent/text/description semantics with READING)
- transport/serial_transport.py: simple SCPI queries with optional numeric slot argument
- main.py: CLI and results
- tests/test_memory.py: simulated device/transport and CLI tests

## Automated tests

```powershell
python -m unittest discover -s tests -v
```

Expected: 69 tests, OK. No physical instrument is accessed by these tests.

## Reference

The user's supplied E364xA User's and Service Guide pp. 74–75, 119–120; E3633A and E3634A User's Guide p. 127; E3632A User's Guide p. 111. These describe state storage and the saved parameters.

## Next milestone

Validate memory commands on both physical reference instruments. Then decide how to show safe application-side configuration snapshots in the GUI without restoring instrument memory on every connection, and implement independent persistent device sessions/worker threads.
