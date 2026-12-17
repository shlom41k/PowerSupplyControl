# PowerSupplyControl — Stage 6.2: recorded measurement graphs

Stage 6.2 replaces the fixed 60-second monitor plot with independently controlled
measurement recording and three synchronized graphs. The instrument-control
behavior, serial settings, driver validation and memory workflows of Stage 6.1.2
are maintained. See STAGE6_1_2.md for details and instrument-specific precautions.

## Install and run on Windows

Update/extract the complete project, keeping your virtual environment.
The graph implementation uses PyQtGraph 0.14.0 and NumPy 2.3.5; these are new
requirements in this project.

```powershell
python.exe -m pip install -r requirements.txt
python.exe .\src\gui_main.py --demo
```

Demo mode uses isolated simulated E3645A (COM35) and E3634A (COM37) instruments.
No real serial ports are opened in demo mode. Close the demo before starting
the application against real instruments:

```powershell
python.exe .\src\gui_main.py
```

## Recording versus monitoring

- Each newly connected device starts in STOPPED graph mode. Its live monitoring
  and measurement cards continue updating irrespective of graph mode.
- RUN begins capturing newly completed valid state acquisitions for the selected
  device. Recording is in the background, per-device, and continues when another
  device is selected. STOP freezes graph data only; it does not switch the
  instrument output OFF or suspend the normal polling loop. No extra SCPI traffic
  is introduced for graph recording.
- RUN following STOP appends new points to the existing data. CLEAR deletes all
  points of the selected recording; if RUNNING it stays in RUNNING mode and adds
  fresh points afterward. There is no time-based or fixed-count truncation.
- Data is captured in the session worker when the complete verified state
  is published, including normal polls and final readbacks of user commands.
  The GUI does not synthesize or interpolate measurement samples. During a long
  instrument command there may be an acquisition gap. STOP/RUN breaks, gaps longer
  than max(5 s, three times the polling interval), and backwards/equal PC timestamps
  are plotted as separate line segments.
- Recording ends on disconnect or communication failure, without losing captured
  data. A sidebar button **Offline recordings** is shown when a disconnected
  session has data; select the recording in the separate window and review/export.
  Reconnecting starts a fresh recording, retaining previous recordings in RAM
  until cleared or program exit. A close warning mentions unsaved in-memory graphs.
- Capture uses compact native double arrays (40 bytes/sample for the raw five
  values). Actual memory usage also includes display buffers. Recording is
  unbounded by count while RAM is available; export before closing the app.
  Continuous archival logging to disk is planned for Stage 6.3.

## Graph controls

Voltage, current and calculated power have blue, green and amber traces and
individual units and vertical scales. Use their checkboxes to display any one,
two, or all three graphs (at least one must remain visible). The horizontal axes
share exactly the same visible PC-local wall-clock time range.

- **All points:** fit the complete recorded interval.
- **Last interval:** show the points in the selected duration ending at the
  newest recorded timestamp: 10/30 s, 1/5/15/30 min, 1/6/12/24 h.
- **Time range:** set From / To in PC-local time, then click Apply.
  The lower and upper times are inclusive; an invalid reversed range is rejected.
  All three channels use the same filter.
- RUNNING mode automatically fits the chosen time filter and disables manual
  plot movement, cursor and exports. In STOPPED mode use the mouse wheel to zoom
  and drag to pan; horizontal changes synchronize across all graphs while
  vertical scaling remains independent. Reset view restores the current filter
  and automatic vertical scales. On smaller screens scroll the detail panel or
  select fewer graphs; the plots expand with the available window height.
- In STOPPED mode, enable Cursor, then drag the vertical line or click a plot.
  All visible lines snap to the same nearest actual measurement in the
  displayed time range. Readout includes local date/time and U/I/P.
- Plot rendering uses a min/max envelope when there are many visible points.
  Peaks, their original timestamps, and discontinuity boundaries are retained.
  Zooming redraws from the original data, and CSV always contains full precision.
  Calculated power is U × I from the same state acquisition; voltage and current
  are measured by consecutive SCPI queries, not physically simultaneous.

## Export

- **Save PNG:** only while stopped and with a non-empty filter. Exports the visible
  graph widgets as one PNG with current scale, enabled cursor/readout, model/COM
  port and local time range. Hidden graphs are not included.
- **Save CSV:** only while stopped and with at least one recorded point. Exports
  ALL captured points for the selected device, regardless of the display filter,
  cursor, zoom or selected graphs. The current working schema is semicolon-separated,
  UTF-8 with BOM, decimal dot, one measurement per row:
  `timestamp_local;timestamp_utc;voltage_v;current_a;power_w;segment;model;port`
  Local and UTC timestamps are ISO 8601 including fractional seconds and timezone
  offset; UTC preserves the absolute acquisition time across time-zone changes.
  Segment identifies discontinuities. Raw numeric values are not rounded to
  the three decimal places used by the measurement cards.
- This CSV is measurement data, not the future overall device/command log.
  The CSV file viewer is a separate planned iteration.

## Bench checklist

Start with both instruments unloaded, output OFF, and external relay/trigger wiring
disconnected if Auto-refresh is selected: memory recalls can briefly energize the
output. Disable Auto-refresh before connecting loaded equipment. STOP is only a
plot-recording command, not an emergency stop or output command.

1. In demo mode connect COM35 and COM37. Both graph panels start STOPPED at
   zero points; live measurements continue.
2. RUN on COM35. Check all three graphs and actual timestamp labels, then select
   COM37 and RUN. Each recording is independent; switching back must show all of
   COM35's recorded data, including samples obtained while COM37 was selected.
3. STOP COM35. Wait while live readings/sample counter advance. Its graph point
   count must stay fixed. COM37 must keep recording.
4. Resume RUN COM35, then STOP again. Verify the existing points are retained,
   new points are appended, and the pause is not bridged by a synthetic line.
5. Show one, two, and all three graphs; check common time scale. Test All points,
   different Last interval values, and From/To with Apply. In STOPPED mode zoom
   or pan one graph; verify the other graphs keep the same X range. Reset view.
6. Enable Cursor, drag it or click each graph. Verify synchronized position and
   U/I/P values. RUN turns Cursor off and disables cursor, zoom and export.
7. With recording stopped, select a non-empty interval and export PNG. Open it
   and verify visible graphs, time axis and cursor. Export CSV and verify it
   contains ALL original points, even when only a portion is visible.
8. CLEAR in STOPPED mode; check zero points. CLEAR while recording; check old
   data are removed and new points continue arriving.
9. With COM35 graph recording nonempty, disconnect COM35 or simulate a link
   failure with the output physically safe. Offline recordings should appear;
   review and export from it. COM37 remains live. Reconnect COM35 and verify
   the new recording is empty until RUN.
10. Repeat relevant checks on real hardware; verify all instrument controls from
    Stage 6.1.2 still work.

## Automated tests

```powershell
python.exe -m unittest discover -s tests -v
```

127 automated tests passed in the development environment, including offscreen
PySide6/PyQtGraph tests, independent session capture without GUI polling, synchronized
zoom, time filters, cursor snap, pause/gap handling, memory retention, CSV and PNG
exports, and disconnected-session review. Actual Windows/DPI and physical instrument
behavior remain to be verified by the user.
