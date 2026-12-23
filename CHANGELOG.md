# Changelog

All notable changes to **PowerSupplyControl** are documented in this file.

Public releases use Semantic Versioning (MAJOR.MINOR.PATCH). The stage numbers
below identify internal development milestones, not public release versions.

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
