"""Compact instrument widgets for the stage 6.1 layout."""
from PySide6.QtCore import Qt, QRectF, QSize
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox, QLabel, QSizePolicy, QStyle, QStyledItemDelegate, QStyleOptionComboBox,
    QStylePainter, QToolButton,
)

from .theme import FG, MUTED, GREEN, OFF_RED, BUSY_ORANGE, UNKNOWN_GRAY

DEVICE_ROLE = Qt.ItemDataRole.UserRole + 1
CONFIG_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_COLORS = {"on": GREEN, "off": OFF_RED, "busy": BUSY_ORANGE, "unknown": UNKNOWN_GRAY}


class DeviceCardDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        return QSize(0, 83)

    def paint(self, painter, option, index):
        data = index.data(DEVICE_ROLE)
        if not data:
            super().paint(painter, option, index)
            return
        model, port, status, kind = data
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        card = QRectF(option.rect).adjusted(1, 1, -1, -5)
        painter.setPen(QPen(QColor("#79a8df" if selected else "#3b495b"), 1))
        painter.setBrush(QColor("#29405a" if selected else "#293849" if hover else "#202c39"))
        painter.drawRoundedRect(card, 6, 6)
        indicator = QRectF(card.right()-40, card.top()+9, 30, 30)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(STATUS_COLORS[kind]))
        painter.drawEllipse(indicator)
        basic = QFont(option.font)
        title_font = QFont(basic)
        if basic.pointSizeF() > 0:
            title_font.setPointSizeF(basic.pointSizeF()+1)
        else:
            title_font.setPixelSize(max(1, basic.pixelSize())+2)
        title_font.setWeight(QFont.Weight.Bold)
        text_left = card.left()+11
        text_width = max(1, indicator.left()-text_left-6)
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        painter.setFont(title_font)
        painter.setPen(QColor(FG))
        painter.drawText(QRectF(text_left, card.top()+7, text_width, 21), align,
                         QFontMetrics(title_font).elidedText(model, Qt.TextElideMode.ElideRight, int(text_width)))
        painter.setFont(basic)
        painter.setPen(QColor(MUTED))
        painter.drawText(QRectF(text_left, card.top()+31, text_width, 17), align, f"{port} · RS-232")
        painter.setPen(QColor(STATUS_COLORS[kind]))
        status_width = max(1, card.width()-22)
        painter.drawText(QRectF(text_left, card.top()+51, status_width, 17), align,
                         QFontMetrics(basic).elidedText(status, Qt.TextElideMode.ElideRight, int(status_width)))
        painter.restore()


class ElidedLabel(QLabel):
    """Single-line label: show full text in tooltip when window is narrow."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("muted")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self._full = ""
        self.setTextFormat(Qt.TextFormat.PlainText)

    def setText(self, text):
        if text != self._full:
            self._full = text
            self.setToolTip(text)
            self._refresh()

    def _refresh(self):
        super().setText(self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, max(0, self.width())))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh()


def _draw_config(p, rect, font, segments, *, enabled=True):
    name, values, range_text = segments
    p.save()
    p.setClipRect(rect)
    p.setFont(font)
    fm = QFontMetrics(font)
    gap = 7
    range_width = fm.horizontalAdvance(range_text) + gap if range_text else 0
    value_width = fm.horizontalAdvance(values) + gap
    name_width = max(0, int(rect.width()) - range_width - value_width)
    align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    p.setPen(QColor(FG if enabled else "#718194"))
    if name_width > 10:
        name_text = fm.elidedText(name, Qt.TextElideMode.ElideRight, max(0, name_width-gap))
        p.drawText(QRectF(rect.left(), rect.top(), name_width, rect.height()), align, name_text)
    left = rect.left()+name_width
    value_space = max(0, rect.right()-range_width-left)
    p.drawText(QRectF(left, rect.top(), value_space, rect.height()), align,
               fm.elidedText(values, Qt.TextElideMode.ElideRight, int(value_space)))
    if range_text:
        p.setPen(QColor(MUTED if enabled else "#718194"))
        p.drawText(QRectF(rect.right()-range_width+gap, rect.top(),
                          range_width-gap, rect.height()), align, range_text)
    p.restore()


class ConfigurationDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        segments = index.data(CONFIG_ROLE)
        if not segments:
            super().paint(painter, option, index)
            return
        painter.save()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.fillRect(option.rect, QColor("#35577c" if selected else "#253141"))
        _draw_config(painter, QRectF(option.rect).adjusted(8, 0, -8, 0), option.font, segments)
        painter.restore()

    def sizeHint(self, option, index):
        return QSize(super().sizeHint(option, index).width(), max(28, option.fontMetrics.height()+8))


class ConfigurationCombo(QComboBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setItemDelegate(ConfigurationDelegate(self))
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(16)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def paintEvent(self, event):
        segments = self.currentData(CONFIG_ROLE)
        if not segments:
            super().paintEvent(event)
            return
        painter = QStylePainter(self)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt)
        rect = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, opt,
                                           QStyle.SubControl.SC_ComboBoxEditField, self)
        _draw_config(painter, QRectF(rect).adjusted(4, 0, -4, 0), self.font(),
                     segments, enabled=self.isEnabled())

    def showPopup(self):
        fm = self.fontMetrics()
        widest = max((fm.horizontalAdvance(self.itemText(i)) for i in range(self.count())), default=0)
        screen = self.screen()
        self.view().setMinimumWidth(min(screen.availableGeometry().width()-20,
                                         max(self.width(), widest+32)))
        super().showPopup()


class PowerButton(QToolButton):
    def __init__(self, callback, parent=None):
        super().__init__(parent)
        self.setObjectName("powerToggle")
        self.setFixedSize(125, 108)
        self.setIconSize(QSize(35, 35))
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.clicked.connect(callback)
        self._appearance = None

    def update_appearance(self, text, kind):
        if self._appearance == (text, kind):
            return
        self._appearance = (text, kind)
        self.setText(text)
        self.setProperty("action", kind)
        self.style().unpolish(self)
        self.style().polish(self)
        pixmap = QPixmap(42, 42)
        pixmap.fill(Qt.GlobalColor.transparent)
        p = QPainter(pixmap)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(STATUS_COLORS[kind]), 3.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(QRectF(8, 8, 26, 26), 132*16, 276*16)
        p.drawLine(21, 4, 21, 19)
        p.end()
        self.setIcon(QIcon(pixmap))
        self.update()
