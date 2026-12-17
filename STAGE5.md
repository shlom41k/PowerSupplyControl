# PowerSupplyControl — Stage 5: persistent device sessions

Python 3.12, pyserial. Stages 1–4 passed the user's bench tests on E3645A (COM35) and E3634A (COM37). Stage 5 has automated simulator coverage, but requires real two-instrument testing. No GUI dependency yet. All earlier commands are available unchanged in src/main.py; see STAGE3.md and STAGE4.md.

## Architecture

- DeviceManager reserves distinct ports and starts one DeviceSession per selected COM port. Both tested instruments report serial number 0, so the session key is the normalized COM port, not the serial number or model. No automatic port probing.
- Each session owns its own non-daemon worker thread, transport, and driver. It enters REMOTE once, identifies the instrument, reads its initial state, then reads supported memory names (or known slot numbers only). READY is published after successful initialization. No automatic OUTP change, SAVE, RECALL, reset, or error-queue clear.
- The optional display animation READING / LOADING is used during initial real operations. E363xA has no name query, so there is no LOADING during listing. Polling does not write to the front display.
- Each device independently polls its actual full state; the default interval is a **delay of 1 second after the previous operation finishes**, not a guaranteed 1 Hz rate. The nine SCPI queries in a snapshot take additional time. Measurements are sequential, not simultaneous; power is computed from those measurements. No catch-up polling bursts.
- Immutable SessionSnapshot objects contain port, identity, profile, latest state, slot metadata, progress, status, error, timestamp (state timestamp UTC), and successful sample count. A GUI can read snapshots on its own timer; GUI code does not perform hardware I/O. A sample is only a latest observed state, not a guarantee of the present physical state; check timestamp and link status.
- Typed session methods return concurrent.futures.Future objects. A user operation waits for any current poll, then runs atomically relative to other session operations; a second outstanding command for that port is refused (no stale queue of control requests). Different workers may run commands concurrently. Future callbacks may run on the worker: they must not touch Qt widgets directly or block/wait for the worker itself. An initial multi CLI deliberately exposes only read, setpoint, range and OFF; all existing validated operations are accessible through the session API and old single-device CLI.
- A ControlRejected guard error refreshes the snapshot and leaves the session active, unless that refresh fails. Other operation/query failures invalidate the snapshot, close the session and report ERROR. No automatic reconnection, replay, rollback or cross-device stop.
- Disconnect cancels a queued command; an already executing command or acquisition finishes (or times out). It requests LOCAL and closes the recognized healthy link. It **does not automatically switch OFF the output**. Front-panel state/protection remains the user's responsibility. After a lost link, neither LOCAL nor OFF can be guaranteed. No force-killing worker threads. A disconnected/failed session can be explicitly reopened after its thread has exited. No stale command runs on the replacement session.

### State transitions

CONNECTING -> READY -> DISCONNECTING -> DISCONNECTED; a failure leads to ERROR.
The manager keeps terminal snapshots for inspection; GUI Devices list should contain only successfully identified/initialized active devices, not pretend a failed connection is usable.

## Windows / PyCharm update

Copy updated src/, tests/, and documentation to the existing project. Keep your .venv. No new dependencies. Existing src/main.py is still the Stage 4 single-port diagnostic; src/multi.py is the new Stage 5 console.

## Bench testing (without external load)

First disconnect external load and ensure both outputs are OFF on the instruments. Check port mapping and do not run two applications against the same COM port. The multi CLI never enables output by itself. The manual output/range/voltage/current safeguards from Stage 3 still apply. Disconnect does not turn outputs OFF.

### Test 1: persistent passive monitoring

```powershell
python.exe .\src\multi.py --ports COM35 COM37 --remote --display --duration 30
```

Expected on both instruments: READING animation, and E3645A additionally LOADING for supported name queries; then stable REMOTE during monitoring. Console shows port, model, READY, per-device sample number (#), output, range, setpoints, measurements, regulation mode, calculated power, and UTC timestamp. Both counts should increase, not necessarily in lockstep. At the end both should be DISCONNECTED; the panels should return to LOCAL and retain their previous output/setpoints. Ctrl+C initiates the same orderly shutdown. A slow serial operation may delay completion; no forced thread termination. A device not READY by the duration deadline is a test failure, not an accepted connection.

### Test 2: select and control two independent devices

```powershell
python.exe .\src\multi.py --ports COM35 COM37 --remote --display --interactive
```

At the PSC> prompt (wait until both show READY via status), enter these commands separately:

```text
status
memory COM35
memory COM37
set COM35 1 0.1
set COM37 2 0.2
status
range COM35 HIGH
status
off COM37
status
```

Check each physical front panel. Only COM35 should change to HIGH; COM37 should retain its own initial range, 2 V, 0.2 A. Both must remain OFF. The interactive console waits for a requested command to complete while both worker threads remain independent. Use status again after a few seconds to observe fresh sample counts. If the initial range of COM35 was already HIGH, choose LOW for a visible change once setpoints fit both ranges.

### Test 3: independent disconnection / reconnection (same interactive session)

```text
disconnect COM35
status
```

Repeat status after waiting for DISCONNECTED. COM37 must remain READY and its sample count must continue to grow. COM35 must return to LOCAL and stop polling. Then:

```text
connect COM35
status
```

Wait for READY (repeat status); initial animation runs again, real values are read, both sessions are active. Try `connect COM35` again while active: it must be refused; the existing connection is unaffected.

### Test 4: failure isolation (optional, without loads)

Keep both outputs physically OFF. With both READY, disconnect only the communication cable of COM35 (not the power-supply output or mains). Wait for the query timeout. `status` should show ERROR for COM35 with no current output/measurement values; COM37 remains READY and produces fresh samples. Cable removal can leave the instrument in REMOTE, and software cannot know the actual output; verify the front panel independently. Reconnect the cable, wait for the old worker to finish and, if the COM number still corresponds to the same instrument, explicitly run `connect COM35`. It must identify and read initial state again. No auto-reconnect. If Windows assigns another port, select the actual port instead.

### Test 5: clean shutdown

```text
quit
```

All healthy instruments should be in LOCAL, all ports freed. Then use the already-tested single-device main.py commands to verify that neither port remains occupied. ERROR after an actual communication failure is not a successful clean disconnect; verify the affected instrument physically.

## Session API for the future GUI

```python
from power_supply_control.sessions import DeviceManager
from power_supply_control.transport.serial_transport import SerialSettings

manager = DeviceManager(poll_interval=1.0)
a = manager.connect(SerialSettings("COM35"), allow_remote=True, display=True)
b = manager.connect(SerialSettings("COM37"), allow_remote=True, display=True)
# Call manager.snapshots() from a GUI timer. Wait for READY before commands.
# a.set_setpoints(voltage=1, current=0.1) returns a Future, not a blocking call.
# b.set_setpoints(voltage=2, current=0.2) may run concurrently.
# For GUI shutdown: manager.request_close(), poll session.alive until all finish.
# For command-line shutdown: manager.close().
```

See src/power_supply_control/sessions.py for explicit output and memory operation guards, and tests/test_sessions.py for reusable simulator examples.

## Tests

```powershell
python -m unittest discover -s tests -v
```

Tests exercise distinct port reservation, per-worker ownership, real progress events, serial-operation ordering, concurrent commands, slow devices, independent failures, cancellation, guard rejection, explicit reconnect, LOCAL failure, and shutdown. They do not interact with physical instruments.

## Next milestone

First validate independent live sessions on both reference instruments, then integrate PySide6: available COM ports dropdown, per-device initialization progress, Devices list, selected-device state and controls, and live measurement plot. Saved configurations remain explicit, with guarded actual recalls as described in STAGE4.md.
