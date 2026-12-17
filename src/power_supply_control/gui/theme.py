"""Dark instrumentation theme, independent of OS color preferences."""
from PySide6.QtGui import QColor, QPalette

BG = "#151b23"
PANEL = "#1d2632"
CARD = "#19212b"
BORDER = "#344151"
FG = "#eef2f6"
MUTED = "#a0afbf"
BLUE = "#83b8ff"
GREEN = "#64d7a7"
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
QFrame#card { background: #19212b; border: 1px solid #344151; border-radius: 7px; }
QLabel#appTitle { font-size: 20px; font-weight: 700; }
QLabel#deviceTitle { font-size: 23px; font-weight: 700; }
QLabel#section { color: #eef2f6; font-size: 14px; font-weight: 700; }
QLabel#muted { color: #a0afbf; }
QLabel#metricLabel { color: #a0afbf; font-size: 11px; font-weight: 600; }
QLabel#metricValue { font-family: "Consolas", "DejaVu Sans Mono"; font-size: 26px; font-weight: 600; }
QLabel#metricValue[kind="voltage"] { color: #83b8ff; }
QLabel#metricValue[kind="current"] { color: #64d7a7; }
QLabel#metricValue[kind="mode"] { color: #d7e5f7; }
QLabel#statusPill { background: #263342; border: 1px solid #46576b; border-radius: 5px; padding: 7px 12px; font-weight: 700; }
QLabel#statusPill[state="on"] { color: #64d7a7; background: #193b33; border-color: #377c65; }
QLabel#statusPill[state="off"] { color: #ed6262; background: #3c2429; border-color: #9c4649; }
QLabel#statusPill[state="unknown"] { color: #8c98a6; }
QLabel#statusPill[state="busy"] { color: #efa64e; background: #3a3025; border-color: #ae7845; }
QLabel#warning { color: #f3ba85; }
QLabel#error { color: #f28c8c; }
QPushButton, QComboBox, QLineEdit, QSpinBox, QDoubleSpinBox { color: #eef2f6; background: #253141; border: 1px solid #46576b; border-radius: 5px; min-height: 28px; padding: 4px 9px; }
QPushButton { font-weight: 600; }
QPushButton:hover, QComboBox:hover { background: #304257; border-color: #79a9e2; }
QPushButton:pressed { background: #1f2b3a; }
QPushButton:disabled, QComboBox:disabled, QLineEdit:disabled { color: #718194; background: #202833; border-color: #344151; }
QPushButton#primary { background: #2c5381; border-color: #588ccc; color: #f3f7fc; }
QPushButton#primary:hover { background: #3d6493; }
QPushButton#primary:disabled { background: #283646; border-color: #344151; color: #718194; }
QToolButton#powerToggle { color: #8c98a6; background: #263342; border: 1px solid #46576b; border-radius: 7px; font-size: 14px; font-weight: 700; padding: 6px; }
QToolButton#powerToggle[action="on"] { color: #64d7a7; background: #193b33; border-color: #377c65; }
QToolButton#powerToggle[action="off"] { color: #ed6262; background: #3c2429; border-color: #9c4649; }
QToolButton#powerToggle[action="busy"] { color: #efa64e; background: #3a3025; border-color: #ae7845; }
QToolButton#powerToggle:hover:enabled { border: 2px solid #99afc6; }
QToolButton#powerToggle:disabled { color: #718194; background: #202833; border-color: #344151; }
QToolButton#powerToggle[action="busy"]:disabled { color: #efa64e; border-color: #ae7845; }
QPushButton#outputOn { color: #82e3b6; border-color: #427963; }
QPushButton#outputOff { color: #f3ba85; border-color: #8a624c; }
QPushButton#outputOn:disabled, QPushButton#outputOff:disabled { color: #718194; border-color: #344151; }
QPushButton[active="true"] { background: #29435e; border-color: #75a5df; color: #a9cfff; }
QLineEdit { background: #121a24; font-family: "Consolas", "DejaVu Sans Mono"; font-size: 16px; }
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
QHeaderView::section { background: #263342; color: #b6c5d6; padding: 6px; border: 0; border-right: 1px solid #344151; font-weight: 600; }
QCheckBox { spacing: 7px; }
QToolTip { background: #263342; color: #eef2f6; border: 1px solid #46576b; padding: 4px; }
"""


def apply_theme(app):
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
        palette.setColor(role, QColor(color))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#718194"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#718194"))
    app.setPalette(palette)
    app.setStyleSheet(STYLES)


def set_property(widget, key, value):
    if widget.property(key) != value:
        widget.setProperty(key, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()
