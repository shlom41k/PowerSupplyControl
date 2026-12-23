"""Explicit dark/light instrumentation themes, independent of OS preferences."""
import re
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QColor, QPalette

BG = "#151b23"
PANEL = "#1d2632"
CARD = "#19212b"
BORDER = "#344151"
FG = "#eef2f6"
MUTED = "#a0afbf"
BLUE = "#83b8ff"
GREEN = "#64d7a7"
POWER = "#e9bc78"
AMBER = "#f3ba85"
RED = "#f28c8c"
OFF_RED = "#ed6262"
BUSY_ORANGE = "#efa64e"
UNKNOWN_GRAY = "#8c98a6"

STYLES = """
QWidget { color: #eef2f6; font-family: "Segoe UI", "DejaVu Sans"; font-size: 12px; }
QMainWindow, QWidget#root, QDialog { background: #151b23; }
QFrame#toolbar, QFrame#sidebar { background: #1d2632; border: 0; }
QFrame#toolbar { border-bottom: 1px solid #344151; }
QWidget#taskBody { background: #1d2632; }
QFrame#sidebar { border-right: 1px solid #344151; }
QFrame#deviceDivider, QFrame#settingsDivider { background: #344151; border: 0; }
QFrame#card { background: #19212b; border: 1px solid #344151; border-radius: 7px; }
QLabel#appTitle { font-size: 20px; font-weight: 700; }
QLabel#deviceTitle { font-size: 23px; font-weight: 700; }
QLabel#section { color: #eef2f6; font-size: 14px; font-weight: 700; }
QLabel#muted { color: #a0afbf; }
QLabel#metricLabel { color: #a0afbf; font-size: 11px; font-weight: 600; }
QLabel#metricValue { font-family: "Consolas", "DejaVu Sans Mono"; font-size: 26px; font-weight: 600; }
QLabel#metricValue[kind="voltage"] { color: #83b8ff; }
QLabel#metricValue[kind="current"] { color: #64d7a7; }
QLabel#metricValue[kind="power"] { color: #e9bc78; }
QLabel#metricValue[kind="mode"] { color: #d7e5f7; }
QLabel#warning { color: #f3ba85; }
QLabel#error { color: #f28c8c; }
QLabel#success { color: #64d7a7; }
QPushButton, QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox, QDateTimeEdit { color: #eef2f6; background: #253141; border: 1px solid #46576b; border-radius: 5px; min-height: 20px; padding: 3px 9px; }
QPushButton { font-weight: 600; }
QPushButton:hover, QComboBox:hover { background: #304257; border-color: #79a9e2; }
QPushButton:pressed { background: #1f2b3a; }
QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled { color: #718194; background: #202833; border-color: #344151; }
QPushButton#primary { background: #2c5381; border-color: #588ccc; color: #f3f7fc; }
QPushButton#primary:hover { background: #3d6493; }
QPushButton#primary:disabled { background: #283646; border-color: #344151; color: #718194; }
QToolButton#graphToggle { font-weight: 700; font-size: 14px; padding: 3px; border: none; }
QToolButton#graphToggle:hover { background: #304257; border-radius: 5px; }
QLabel#protectionBadge { background: #253141; color: #a0afbf; border-radius: 8px; padding: 2px 6px; font-size: 11px; font-weight: 600; }
QLabel#protectionBadge[kind="on"] { background: #193b33; color: #64d7a7; }
QLabel#protectionBadge[kind="trip"] { background: #3c2429; color: #ed6262; }
QLabel#captureStatus[recording="true"] { color: #64d7a7; }
QLabel#captureStatus[recording="false"] { color: #a0afbf; }
QToolButton#powerToggle { color: #8c98a6; background: #263342; border: 1px solid #46576b; border-radius: 7px; font-size: 14px; font-weight: 700; padding: 6px; }
QToolButton#powerToggle[action="on"] { color: #64d7a7; background: #193b33; border-color: #377c65; }
QToolButton#powerToggle[action="off"] { color: #ed6262; background: #3c2429; border-color: #9c4649; }
QToolButton#powerToggle[action="busy"] { color: #efa64e; background: #3a3025; border-color: #ae7845; }
QToolButton#powerToggle:hover:enabled { border: 2px solid #99afc6; }
QToolButton#powerToggle:disabled { color: #718194; background: #202833; border-color: #344151; }
QToolButton#powerToggle[action="off"][confirmedPending="true"]:disabled { color: #ed6262; background: #3c2429; border-color: #9c4649; }
QToolButton#powerToggle[action="busy"]:disabled { color: #efa64e; border-color: #ae7845; }
QPushButton#outputOn { color: #82e3b6; border-color: #427963; }
QPushButton#outputOff { color: #f3ba85; border-color: #8a624c; }
QPushButton#outputOn:disabled, QPushButton#outputOff:disabled { color: #718194; border-color: #344151; }
QPushButton[active="true"] { background: #29435e; border-color: #75a5df; color: #a9cfff; }
QLineEdit { background: #121a24; font-family: "Consolas", "DejaVu Sans Mono"; font-size: 16px; }
QLineEdit#voltageInput, QLineEdit#currentInput { font-weight: 700; font-size: 19px; color: #de858b; }
QLineEdit#voltageInput:disabled, QLineEdit#currentInput:disabled { color: #718194; }
QLabel[trip="true"] { color: #ed6262; }
QLabel#metricValue[trip="true"] { color: #ed6262; }
QLabel#metricValue[unregulated="true"] { color: #e9bc78; }
QLineEdit:focus { border-color: #83b8ff; }
QLineEdit[dirty="true"] { border-color: #d6a365; }
QComboBox QAbstractItemView { background: #253141; color: #eef2f6; selection-background-color: #37577c; border: 1px solid #46576b; }
QListWidget { border: 0; background: transparent; outline: 0; }
QListWidget::item { background: #202c39; border: 1px solid #3b495b; border-radius: 6px; padding: 10px 10px; margin: 0 0 6px 0; }
QListWidget::item:selected { background: #29405a; border: 1px solid #79a8df; color: #eef2f6; }
QListWidget::item:hover:!selected { background: #293849; }
QProgressBar { background: #131a22; border: 1px solid #3b495b; border-radius: 4px; color: #eef2f6; text-align: center; min-height: 15px; }
QProgressBar::chunk { background: #487eb9; border-radius: 3px; }
QScrollArea { border: 0; background: transparent; }
QScrollBar:vertical { background: #1b2430; width: 9px; margin: 0; }
QScrollBar::handle:vertical { background: #42576c; border-radius: 4px; min-height: 25px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QTableWidget { background: #151c25; alternate-background-color: #1b2531; gridline-color: #303d4c; border: 1px solid #344151; border-radius: 5px; }
QTableWidget::item:selected { background: #294a70; color: #eef2f6; }
QComboBox[profileSelection="row"], QDoubleSpinBox[profileSelection="row"], QLineEdit[profileSelection="row"] { background: #294a70; border-color: #75a5df; }
QComboBox[profileSelection="active"], QDoubleSpinBox[profileSelection="active"], QLineEdit[profileSelection="active"] { background: #3d6493; color: #f3f7fc; border-color: #83b8ff; }
QDoubleSpinBox[profileSelection="row"]:disabled, QLineEdit[profileSelection="row"]:disabled,
QDoubleSpinBox[profileSelection="active"]:disabled, QLineEdit[profileSelection="active"]:disabled { background: #283646; color: #a0afbf; }
QDoubleSpinBox QLineEdit[profileSelection="row"], QDoubleSpinBox QLineEdit[profileSelection="active"] { border-color: transparent; }
QHeaderView::section { background: #263342; color: #b6c5d6; padding: 6px; border: 0; border-right: 1px solid #344151; font-weight: 600; }
QCheckBox { spacing: 7px; }
QRadioButton { spacing: 5px; }
QToolTip { background: #263342; color: #eef2f6; border: 1px solid #46576b; padding: 4px; }
"""


_LIGHT = {
    "#151b23": "#eef2f6",
    "#1d2632": "#e4eaf1",
    "#19212b": "#ffffff",
    "#344151": "#c4cfdb",
    "#eef2f6": "#203244",
    "#a0afbf": "#53667b",
    "#83b8ff": "#1763ac",
    "#64d7a7": "#087a55",
    "#f3ba85": "#99520c",
    "#f28c8c": "#b52c37",
    "#ed6262": "#c12e39",
    "#de858b": "#963e49",
    "#efa64e": "#ad600e",
    "#8c98a6": "#637588",
    "#d7e5f7": "#294c72",
    "#263342": "#e1e8ef",
    "#46576b": "#a6b6c7",
    "#193b33": "#d7f1e5",
    "#377c65": "#82b9a2",
    "#3c2429": "#fbe2e4",
    "#9c4649": "#da8d91",
    "#3a3025": "#fff0d8",
    "#ae7845": "#c9a16e",
    "#253141": "#f4f7fb",
    "#304257": "#dfebf8",
    "#79a9e2": "#699acf",
    "#1f2b3a": "#cbdced",
    "#718194": "#8492a1",
    "#202833": "#e6ebf0",
    "#2c5381": "#245e9a",
    "#588ccc": "#437fb8",
    "#f3f7fc": "#ffffff",
    "#3d6493": "#3777b8",
    "#283646": "#dae3ed",
    "#99afc6": "#546d88",
    "#82e3b6": "#087a55",
    "#427963": "#82b9a2",
    "#8a624c": "#d4a680",
    "#29435e": "#d8e8f9",
    "#75a5df": "#77a2d0",
    "#a9cfff": "#194d80",
    "#121a24": "#ffffff",
    "#d6a365": "#b27a28",
    "#37577c": "#c1daf6",
    "#202c39": "#f0f4f8",
    "#3b495b": "#c1cdd9",
    "#29405a": "#d7e7f8",
    "#79a8df": "#6a9aca",
    "#293849": "#e4edf8",
    "#131a22": "#e8edf3",
    "#487eb9": "#4386c4",
    "#1b2430": "#e5eaf0",
    "#42576c": "#a3b5c8",
    "#151c25": "#ffffff",
    "#1b2531": "#edf2f7",
    "#303d4c": "#d0dae5",
    "#294a70": "#d6e7fa",
    "#b6c5d6": "#42566c",
    "#355a84": "#bcd8f6",
    "#35577c": "#c1daf6",
    "#e9bc78": "#a36a10",
    "#455568": "#9cacc0",
    "#e8c67c": "#966016",
    "#ffe1a2": "#724600",
    "#c49af5": "#7042ac",
    "#49d3dc": "#087980",
}


def current_theme():
    app = QApplication.instance()
    if app is None:
        return "dark"
    return app.property("psc_theme") or "dark"


def themed(value):
    return _LIGHT.get(value, value) if current_theme() == "light" else value


def apply_theme(app, mode="dark"):
    app.setProperty("psc_theme", "light" if mode == "light" else "dark")
    app.setStyle("Fusion")
    palette = QPalette()
    for role, color in (
        (QPalette.ColorRole.Window, BG), (QPalette.ColorRole.WindowText, FG),
        (QPalette.ColorRole.Base, CARD), (QPalette.ColorRole.AlternateBase, PANEL),
        (QPalette.ColorRole.Text, FG), (QPalette.ColorRole.Button, PANEL),
        (QPalette.ColorRole.ButtonText, FG), (QPalette.ColorRole.Highlight, "#355a84"),
        (QPalette.ColorRole.HighlightedText, FG), (QPalette.ColorRole.ToolTipBase, PANEL),
        (QPalette.ColorRole.ToolTipText, FG),
    ):
        palette.setColor(role, QColor(themed(color)))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(themed("#718194")))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(themed("#718194")))
    app.setPalette(palette)
    app.setStyleSheet(re.sub(r"#[0-9a-fA-F]{6}\b", lambda m: themed(m.group(0)), STYLES))


def set_property(widget, key, value):
    if widget.property(key) != value:
        widget.setProperty(key, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()
