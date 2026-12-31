# Changelog

All notable changes to **PowerSupplyControl** are documented in this file.

Public releases use Semantic Versioning (MAJOR.MINOR.PATCH). The stage numbers
below identify internal development milestones, not public release versions.

## [1.6.0] — 2026-12-30

### Added

- Hardware-validated Agilent 33250A function/arbitrary waveform generator
  in the main Devices workspace via the dedicated Generator (RS-232)
  connection interface. Independent per-port settings and reservations,
  mixed PSU/generator use, Say BEEP, Read error and SCPI trace.
- Compact generator editor with frequency/period, voltage entry modes,
  waveform-specific controls, output state, Sync/polarity, Continuous,
  Burst, Sweep, AM/FM/FSK, BUS trigger and calculated waveform preview.
- Four hardware configuration slots, with non-destructive catalog refresh,
  OFF-only Set/Save/Recall and verified output state.
- Built-in and stored ARB selection, normalized custom sample/control-point
  editor with CSV import/export (2–65536 samples), protected VOLATILE
  upload, ARB carrier in supported advanced modes, and persistent ARB
  Copy/Delete/Refresh. Named entries are never silently overwritten or
  deleted; active/ON deletion is blocked and the resulting catalog verified.
- Isolated generator demonstration mode, simulated SCPI/GUI regression
  tests, and generator panel/ARB smoke coverage for the packaged application.

### Changed

- Optimize generator Continuous Set using verified deltas, avoid repeat
  upload of an unchanged local ARB, and reduce memory queries while
  retaining active setting readback and error/status checks.
- Release version 1.6.0 in the application and Windows resource metadata.
- README and supported-instrument table updated for the new interface.

### Validation and scope

- Project owner accepted the real 33250A integration through final
  development Stage 4.5 (1.6.0-dev.14). The tested firmware was
  1.05-1.01-1.00-03-1 with RS-232 115200 8N1 and Modem handshake.
- Generator previews are calculated; actual analog output, undocumented
  settings and other generator models are not claimed to be supported.
  Output Profiles and Power Sequencing remain PSU-only.
- No production driver or GUI behavior changes from the accepted dev.14
  in the final source package. Native Windows build and CI acceptance are
  pending; see RELEASE_1_6_0.md for release checks.

Development details: STAGE_1_6_*.md (Stages 1–4.5).

## [1.5.0] — 2026-12-29

### Added

- FNIRSI DPS-150 support over dedicated USB binary communication (FW V1.2,
  DF V1.0 for full control), including manual control, live input voltage
  and temperature, polling settings, hardware OVP/OCP/OPP/OTP/LVP thresholds,
  fault monitoring, and six hardware V/I presets with PC-side names.
- DPS-150 integration with Power Cycling, Custom Profile and mixed-interface
  Power Sequencing, including verified transitions, WAIT USER, STOP and
  shared Offline recordings.
- USB software CC supervision enabled by default (50 ms), with confirmed
  enable and timeout settings restored per device across launches.
- Packaged smoke test now includes a simulated DPS-150 in the four-device,
  five-channel sequence and checks the complete recording CSV round trip.

### Changed

- Refined the DPS-150 header and protection layout; show input voltage and
  temperature next to the output status indicator.
- Release version 1.5.0 in the GUI and Windows executable metadata.
- Compact README with collapsible feature sections and updated device table.

### Validation

- Project owner confirmed the hardware integration and final Stage 4.6.2
  layout. Windows source/EXE build and CI artifact validation of this
  release package are pending. Only the stated DPS-150 firmware combination
  was bench-tested; software protection remains sampled, not hardware-timed.

## [1.5.0-dev.9] — Development Stage 4.6.2

- Move the DPS-150 input voltage and temperature to a separate two-line,
  left-aligned readout directly before the output status indicator. Keep
  the identity and firmware column independent; reserve width for normal
  digit variations and show separate placeholders for unavailable values.
  Other device headers and instrument behavior are unchanged.

## [1.5.0-dev.8] — Development Stage 4.6.1

- Re-deliver the current Power Sequencing GUI in the incremental update:
  older local copies of the 1.4 development dialog only allow DEMO.
  Restore normal-mode execution with explicit safety confirmation, while
  preserving preflight, reservation, monitoring and verified shutdown.
- Extend the existing normal-mode GUI regression with simulated USB
  DPS-150 alongside RS-232 and Ethernet. No changes to the drivers or
  default/persisted CC policy from Stage 4.6.

## [1.5.0-dev.7] — Development Stage 4.6

- DPS-150 software CC supervision defaults to enabled with 50 ms timeout.
  Remember both settings after a successful Set, per instrument (USB
  serial or COM endpoint fallback), with separate demo/live preferences.
- Include DPS-150 V1.2 / DF V1.0 in Power Sequencing, using the verified
  binary session lease alongside RS-232 and Ethernet sources. Support
  SET V/I, ON/OFF, WAIT CV, WAIT USER, repeats, STOP, shared offline
  recordings and fault cleanup. Validate the entire projected DPS-150
  timeline before the first sequence mutation.
- Mixed byte-level simulator tests include cross-instrument shutdown,
  loss of USB link, preflight rejection and common recordings. Physical
  DPS-150 sequencing and GUI/CI checks remain to be verified.

## [1.5.0-dev.6] — Development Stage 4.5

- USB Settings for DPS-150: per-port persisted full-snapshot polling
  delay (100–10000 ms, default 500 ms) and response timeout.
- Move input voltage and temperature to the device header; preselect
  the memory Load checkbox on a new confirmed healthy OFF connection.
  Enabling output or starting a profile revokes that selection.
- Enable single-instrument Power Cycling and Custom Profile on DPS-150
  V1.2 / DF V1.0 using the existing protected session reservation,
  readback, graph recording, STOP and profile-file paths. Validate every
  V/I transition and repeat boundary against a fresh binary snapshot.
  Detect changed thresholds/working values and sampled protection trips;
  do not modify memory groups or protection settings.
- Power Sequencing for DPS-150 remains reserved for Stage 4.6. New USB
  polling rates and profile execution await hardware validation.

## [1.5.0-dev.5] — Development Stage 4.4B

- Add all six DPS-150 memory groups (M1–M6) to Saved configurations.
  Their actual V/I is read from the full binary snapshot; Refresh uses
  one query with no recall scan or output/setpoint changes.
- Save and Recall use independently verified V/I registers, OFF-only
  preflight, stale-selection checks and 200 ms per-write settling.
  These operations are enabled on the hardware-validated FW V1.2 /
  DF V1.0 pair; no native group-select or automatic output enable.
- Add PC-only names for individual groups, independent of other
  instruments and separated between demo and real settings.
- Stage 4.4A hardware trace: all six groups confirmed with 48 V/I
  writes and original values restored; persistence across a power
  cycle has not yet been tested.

## [1.5.0-dev.4] — Development Stage 4.3

- Add DPS-150 sampled software CC supervision, disabled by default, with
  user-selectable timeout (default 1000 ms). Keep all hardware threshold
  controls and the software timeout on a single compact input row.
- Latch observed hardware fault codes and unknown regulation states even
  when software CC supervision is disabled. Send OFF once when an ON flag
  is observed, then verify a full binary snapshot. No redundant OFF write
  if the instrument already reports OFF.
- Display TRIPPED, record one fault marker per latch during graph capture,
  retain the cause on reconnect to the same port in the current process,
  and block writes/enabling until a fresh healthy OFF readback allows a
  software-only Reset trip. No unvalidated hardware fault-clear command.
- Communication failures do not imply successful shutdown; report whether
  OFF could be verified. Output Profiles and Power Sequencing for DPS-150
  remain disabled until the next stage.

## [1.5.0-dev.3] — Development Stage 4.2

- Add DPS-150 hardware threshold read/write: OVP, OCP, OPP, OTP and LVP.
  V1.2 / DF V1.0 write registers confirmed by the Stage 4.1 bench test.
- Compact collapsible Protection panel, one horizontal row for values and
  Set/Get. Display confirmed thresholds separately from unsaved edits.
- Get reads one full binary snapshot. Set sends only changed thresholds,
  with fresh OFF preflight, stale-draft rejection and individual readback.
- Keep the confirmed 200 ms protection write delay. Do not blindly retry
  writes or roll back after uncertain communication; stop and report actual
  state when it can be verified.
- Preserve the existing 5 A output rating and setpoint/protection guards.
  Zero/disable semantics, live threshold writes, trip handling and software
  CC supervision for DPS-150 are not validated or enabled by this stage.

## [1.4.0] — 2026-12-27

- Enable Power Sequencing on normal protected RS-232 and Ethernet sessions,
  with explicit load/protection confirmation and fresh preflight. Preserve
  runtime reservations, verified command path, STOP and per-instrument OFF
  reporting. DEMO stays isolated.
- Define multi-instrument and shared-output sequences, timed steps, WAIT CV,
  WAIT USER / Next step, finite and continuous execution, portable JSON
  scenarios and explicit logical-source mapping.
- Capture all participating channels independently and display overlaid
  V/I/P in Offline recordings after a recorded run. Export/reopen a complete
  sequence as one CSV, with source identities, colors, ON/OFF/fault events and
  user annotations. Ordinary CSVs also support persistent user markers.
- Add normal-mode GUI regressions with simulated transports and extend the
  frozen executable smoke test to cover a multi-instrument CSV round trip.
- Set the application and Windows resource version to 1.4.0. The Windows
  build uses Python 3.14 in CI and supports 3.15 locally with compatible
  packages. Bench acceptance is pending; precise-timer warning remains open.

## [1.4.0-dev.11] — Development Stage 8

- Export a complete Power Sequencing recording as one versioned CSV: sources,
  colors, original samples and segments, ON/OFF and protection events,
  run timing/status and user markers.
- Offline recordings automatically detects and opens group or ordinary CSVs.
  User markers can be added, edited, deleted and saved for either format.
- Preserve old single-source CSV headers when no user markers are present.
  Exports retain all original data irrespective of visibility, zoom or filters.
  Imported files are not changed until an explicit save; a copy is suggested.
- Validate marker anchors and group references; write CSV atomically.
- Power Sequencing editor and instrument control unchanged; DEMO-only
  execution remains in effect. Precise-timer warning remains open.

## [1.4.0-dev.10] — Revised Development Stage 7

- Based on the approved dev.8 after rolling back the original dev.9.
- Leave the Power Sequencing editor and requested-voltage preview unchanged.
- Add completed Sequence entries to Offline recordings: overlay measured
  V/I/P for every participating source, using the common PC-time axis.
  Both Separate graphs and Combined graph retain the source colors.
- Capture real samples independently of earlier/manual recordings, through
  WAIT USER and cleanup; retain each completed recorded run in memory.
  No extra instrument commands or explicit acquisition timers.
- Source visibility, compact source-colored ON/OFF and fault events,
  original-sample cursors A/B for the selected source, time filters, labelled
  user annotations, and PNG export. Existing ordinary graphs/CSV unchanged.
- Shared CSV and persistent annotations deferred to Stage 8. Precise-timer
  warning remains open; sequencing execution still restricted to DEMO.

## [1.4.0-dev.8] — Development Stage 6.2

- Fix recursive row selection in the Power Sequencing editor: one
  guarded selection-model update, and guards for reentrant focus,
  selection refresh and wheel forwarding. Preserve row highlighting and
  wheel scrolling. No changes to device control or graph storage.
- Add a Qt regression test injecting a nested FocusIn event during a
  current-cell change. Windows verification of the reported precise
  timer warning is still pending.

## [1.4.0-dev.7] — Development Stage 6.1

- Keep only verified ON/OFF events and faults on sequence graphs; normal
  cleanup adds no redundant marker if all outputs were already confirmed OFF.
  All sequence steps remain in the activity journal.
- Short labels, green ON, blue OFF, red faults; labels on the first visible
  graph only, with collision avoidance and complete tooltips. Previously
  saved Stage 6 CSVs hide nonessential sequence markers on display.
- Round-trip protection events in CSV, including original measured sample
  (if available) and OFF verification. Retain the old seven-column
  measurement format and Stage 6 nine-column sequence format.
- No change to SCPI operations, polling, manual annotations or sequence
  execution permissions.

## [1.4.0-dev.6] — Development Stage 6

- Power Sequencing Record graphs: automatically record every participating
  channel from successful preflight through final OFF verification, including
  WAIT USER. Preserve manually running recordings and existing points.
- Shared UTC sequence markers on participating graphs, including confirmed
  commands, waits, manual advancement, cycles and terminal status.
- Save and reopen sequence markers with measurement CSV; retain support for
  legacy measurement-only CSV. Activity journal records sequence run IDs,
  step details and final verification results.
- Persist Record graphs in portable scenario schema v2; load legacy v1
  scenarios with recording enabled. Execution remains DEMO-only.

## [1.4.0-dev.5] — Development Stage 5

- Save and load versioned JSON power sequences using logical source names.
  Files do not contain runtime session IDs, connection addresses, device
  identities, hardware protection policies or prior RUN authorization.
- Explicit one-to-one mapping to compatible connected instruments, with
  checks for channel layout, current range, known protection and complete
  sequence transitions. No automatic binding, device writes or clamping.
- Role names and current instruments displayed together; loaded file name
  and edited state shown in window title. Atomic saving, interactive example
  and regression tests. Power Sequencing execution remains DEMO-only.

## [1.4.0-dev.4] — Development Stage 4

- Table wheel events scroll the table rather than changing closed device/action selectors or numeric values.
- WAIT USER and Next step: an explicit, indefinite, supervised pause with no
  instrument commands, released only by the user or stopped by STOP or a fault.
- Manual waits cannot be queued or used to skip timed waits, CV checks or
  verified actions. Active row and step-index preview show manual waits.
- Finite and continuous plans supported. DEMO-only execution remains in effect.

## [1.4.0-dev.3] — Development Stage 3

- Compact sequence table (1 pt smaller font, 24 px rows).
- DEMO-only sequence RUN/STOP, immutable runtime bindings, live step shading
  and cycle progress, per-instrument final OFF result.
- Reserve participating physical devices; keep unrelated devices available.
  Main power button routes STOP to the owning sequence; orderly close waits
  for both profile and sequence shutdown.
- Sequence graph recording and portable sequence files remain future stages.

## [1.4.0-dev.2] — Development Stage 2

- Non-modal Power Sequencing editor with runtime session/channel selection,
  editable steps, cycle count, cached validation and stacked voltage preview.
- Retain unavailable targets without implicit rebinding on reconnect.
- Demo example and adaptive main toolbar; RUN remains disabled in Stage 2.

## [1.4.0-dev.1] — Development Stage 1

- Extend the existing sequence coordinator with global WAIT and time-bounded
  WAIT CV steps; optional CV wait targets a channel or all channels of an instrument.
- Multi-session reservation, whole-plan read-only validation and independently
  initiated, verified OFF attempts across participating sessions.
- Isolated multi-instrument CLI demonstration and regression coverage.
- No Power Sequencing GUI or hardware validation yet.

## [1.3.2] - 2026-12-23

### Added

- Display the application version in the bottom-right corner of the main window,
  using the same version as the Windows build.
- Offline recordings: independent, synchronized A/B crosshair cursors with
  signed B−A differences in time, voltage, current and power. Each cursor snaps
  to an original measurement and keeps it across zoom and layout changes.
- User-labelled markers on the selected original signal, with rename/delete
  controls and PNG export. These annotations are separate from protection
  events and do not modify measurement CSV files. Markers remain in the
  current offline view only.

### Changed

- Retain the previously validated 1.3.1 serial communication, protections,
  output profiles and Windows CI configuration. Live graphs retain one cursor.

## [1.3.1] - 2026-12-23

### Added

- Persistent, per-COM-port RS-232 settings, including port settle, remote
  settle and SCPI command delays (all default to 0 ms).
- Read error: read one SCPI error-queue entry through the existing session,
  show the code/message and log the diagnostic event without clearing the
  remaining entries.
- Standalone RS-232 identification and E3634A Refresh trace examples.

### Changed

- Group serial settings into Connection, SCPI communication and State polling.
- Document the owner-tested E3634A/CH348L configuration: 500 ms SCPI
  delay; 250 ms failed in this setup. No adapter-specific delays are applied
  automatically. Explicit OUTP OFF bypasses the configured SCPI delay;
  the subsequent verification remains paced.
- Retain the 1.3.0 instrument registry, output profiles, dependency pins,
  icon and Windows GitLab CI workflow.

## [1.3.0] - 2026-12-22

### Added

- Output Profiles: Power Cycling (finite cycles or continuous operation) and
  Custom Profile (up to 100 timed ON/OFF steps), with per-channel V/I for E3648A.
- Background sequence engine using existing device sessions, exclusive
  physical-device reservation, verified control commands, sampled protection
  monitoring and priority OFF on completion, STOP or execution failure.
- Live progress, nominal voltage preview with executing-step highlight,
  optional graph recording, and profile events in the activity journal.
- Save/Load of validated, versioned JSON profile files, portable across devices
  with compatible channel layouts and active limits; three sample profiles.

### Changed

- Compact Custom Profile layout and table rows; corrected ON/OFF popup and
  distinct selected-row/active-cell colors in both themes.
- Local build script accepts Python 3.14 and 3.15; CI remains on Python 3.14.
- Central release version updated to 1.3.0. Runtime dependency pins, device
  registry, icon and established Windows CI workflow retained.

### Limitations

- Profiles run on one physical instrument at a time. E3648A has a common
  OUTPUT and requires OFF between changes to V/I. Timing is host-scheduled,
  with communication and verification overhead, not hard real-time.
- No automatic protection reset or threshold adjustment during profiles;
  unsuccessful OFF verification is explicitly reported. Multi-device
  Power Sequencing remains future work.

## [1.2.0] - 2026-12-21

### Added

- E3648A dual-output support over one RS-232 session, bench-tested on real
  hardware by the owner through development stage 5.2. Other dual-output
  models remain unsupported until validated.
- Nested channel cards and persistent channel aliases; independent V/I,
  LOW/HIGH, OVP, CC timeout, live measurements, recordings and graph exports.
- Shared OUTPUT, shared five-slot memory, per-channel configuration observations
  and synchronized TRIPPED / Reset trip behavior. Trips identify the originating
  channel and request common OUTPUT OFF, with events in active graphs and logs.
- COM39 E3648A simulator, production dispatch regression tests and extended
  packaged GUI smoke test covering single-channel, dual-channel and Ethernet.

### Changed

- Optimized E3648A SCPI exchanges: separate control/protection Get, early fault
  detection, priority OFF, deferred measurement readback and FAST polling.
- Unified manual Refresh and Auto-refresh on connect: read each shared slot
  once, finish at 0 V / 0.1 A on every channel and verify output OFF.
  The unloaded-bench checkbox is required; redundant Refresh modal removed.
  Saved slot contents are not overwritten.
- Startup auto-refresh skips an already enabled output, latched protection
  (and tracking/coupling on E3648A). Retains shared trip latch on reconnect.
- Central version set to 1.2.0; remove E3648A BENCH header marker. Include
  the icon selected and previously approved by the owner. Retain the tested
  Python 3.14 runtime, dependency pins and Windows GitLab CI workflow.

### Limitations

- E3648A OUTPUT ON/OFF applies to both channels; setpoint, range and OVP
  changes require both outputs OFF. Tracking and trigger coupling must be
  disabled. Software protection remains sampled, not a safety guarantee.
- No change to the supported single-channel / N5700 model lists or Ethernet
  protocol; Power Sequencing and programmable profiles are future work.

## [1.1.0] - 2026-12-21

### Added

- Universal connection panel and capability-adaptive GUI.
- Raw TCP Ethernet control for all 24 registered N5700 models
  (N5741A–N5752A and N5761A–N5772A), available without a launch flag.
  Bench-tested on N5767A; the remaining models have simulated profile,
  identification and limit checks and await individual hardware testing.
- Persistent user-defined instrument names and last entered Ethernet address/port.
- Configurable UNR software protection with per-instrument persistence:
  enable, startup timeout (default 500 ms) and retry delay (default 20 ms).
- Simulator coverage for serial and Ethernet together in the frozen-app smoke test.

### Changed

- Refined N5700 identification and verified startup settling; optimized
  SCPI enable preflight without removing protection and output checks.
- Connect handles identification automatically; Devices selection synchronizes
  the interface and Ethernet endpoint; Disconnect targets the selected matching
  device. Removed the separate Identify button and experimental modal.
- Protection layout: separators in both serial and Ethernet device panels,
  balanced spacing around N5700 UNR controls, compact grouped actions.
- Connection cards wrap long TCP/model headings and remain within the sidebar.
  Ready-list cards are fully populated before insertion and drawing is clipped
  to the item rectangle.
- Central version set to 1.1.0. Existing Windows GitLab CI workflow retained,
  with source tests and simulator smoke coverage extended.

### Compatibility

- Existing serial operation, CSV formats, user settings and daily JSONL logs
  retained. The former experimental launch flag is accepted but no longer
  required. N5700 memory recall and automatic hardware trip clearing remain
  unavailable; UART remains reserved.

## [1.0.0] - 2026-12-19

First release prepared from Stage 6.5.5; Windows GitLab CI and local EXE startup verified by the owner.

### Added

- Application icon in PNG and multi-resolution Windows ICO formats.
- Centralized version, build date and Git commit metadata.
- Unified PyInstaller build script for local and CI builds.
- GitLab CI pipeline with automated tests, Windows EXE build and simulator smoke test.

### Changed

- Aligned local and CI builds with the bench-tested Python 3.14 environment (PySide6 6.12.1 and NumPy 2.5.5).

### Removed

- Log details button and dialog; logging and visible error reporting are retained.

## Development history

- **Stage 6.5.5** — Daily JSONL journals in the application directory, automatic midnight rollover and append on restart, Events only and Standard logging modes, persistent logging preferences, and a compact Graphs toolbar.
- **Stage 6.5.4** — Memory-efficient recording blocks, peak-preserving display reduction in the main window, full-resolution offline graphs, protection event markers, and faster polling and configuration scans.
- **Stage 6.5.3** — Optimized SCPI command and readback sequences, prioritized Output OFF, 10 ms default sampled CC timeout, improved TRIPPED device cards, and fixed mouse text selection in setpoint fields. Bench-tested on E3645A and E3634A.
- **Stage 6.5.2** — Independent Output and Protection Set/Get operations, non-writing automatic threshold proposals, confirmed protection status badges, independent configuration recall, and persistent Protection panel state.
- **Stage 6.5.1** — Fixed the serial query validator to support SCPI MIN/MAX arguments used by protection limits.
- **Stage 6.5** — Model-dependent hardware OVP/OCP controls, sampled CC timeout protection, latched TRIPPED state and reset, Output Get button, compact measurement cards, and offline crosshair cursors.
- **Stage 6.4.2** — Rearranged Y-scale controls, applied numeric Y limits with Enter, and rounded slider-adjusted limits to one decimal place.
- **Stage 6.4.1** — Y-scale radio buttons and live Min/Max sliders for independent offline axis scaling; bold voltage and current limit fields.
- **Stage 6.4** — CSV import in Offline recordings, combined U/I/P plots with independent Y axes, persistent viewer access, reduced tooltips, and fixed the logging file-dialog import.
- **Stage 6.3** — Application-wide JSONL activity logging independent of graph capture, constant OUTPUT button text, and persistent Graphs panel state.
- **Stage 6.2.5** — Compact 980 × 700 default window, redesigned instrument header, adaptive measurement fonts, and removal of the Unsaved edits label.
- **Stage 6.2.4** — Light/Dark radio buttons, streamlined instrument controls and status indicators, matching Power colors, graph command icons, and direct disconnect without a confirmation dialog.
- **Stage 6.2.3** — Persistent Light/Dark themes, compact panels, collapsible graphs, Power-only/1 min default view, automatic graph RUN on output enable, FAST 20/50 ms delay options, and direct application close.
- **Stage 6.2.2** — Reduced ordinary control heights, grouped graph controls on single rows, and made Offline recordings resizable and maximizable.
- **Stage 6.2.1** — Live voltage/current on all device cards, compact controls, configurable FAST/SLOW polling and delays, and standardized seven-column measurement CSV export.
- **Stage 6.2** — Independent per-device U/I/P recording, synchronized time axes and cursors, time filters, RUN/STOP/CLEAR controls, PNG/CSV export, and offline viewing of disconnected sessions.
- **Stage 6.1.2** — Enabled automatic configuration refresh by default, kept Set available after Recall, regrouped memory buttons, and widened disconnect confirmation buttons.
- **Stage 6.1.1** — Live voltage/current setting, Set replacing Apply, one-second HELLO WORLD/BEEP messages, simplified output and recall actions, and clearable connection errors.
- **Stage 6.1** — Redesigned connection and instrument panels, colored device status indicators, compact single output toggle, measured-value cards, configuration value observations, and instrument identification actions.
- **Stage 6** — First PySide6 desktop interface with multi-device selection, serial settings, monitoring and output controls.
- **Stage 5** — Independent persistent device sessions, worker threads, background state polling, and per-device connection lifecycle.
- **Stage 4** — Instrument memory listing, explicit save and recall operations, and readback verification.
- **Stage 3** — Validated voltage/current setpoint changes, LOW/HIGH output ranges, and verified output control.
- **Stage 2.1** — Real acquisition progress milestones and READING display animation.
- **Stage 2** — Family-specific E364xA/E363xA drivers, read-only instrument state queries, measurement acquisition and calculated power.
- **Stage 1** — RS-232 transport, COM-port selection, SCPI identification and device model registry.

The development history records the functionality introduced at each milestone.
For current behavior and instrument safety limitations, refer to the README and
release documentation.
