# Changelog

All notable changes to **PowerSupplyControl** are documented in this file.

Public releases use Semantic Versioning (MAJOR.MINOR.PATCH). The stage numbers
below identify internal development milestones, not public release versions.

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
