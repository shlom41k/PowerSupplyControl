"""Compact instrument widgets for the stage 6.1 layout."""
from PySide6.QtCore import Qt, QRectF, QSize, QPointF
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QComboBox, QLabel, QSizePolicy, QStyle, QStyledItemDelegate, QStyleOptionComboBox,
    QStylePainter, QToolButton,
)

from .theme import FG, MUTED, BLUE, GREEN, OFF_RED, BUSY_ORANGE, UNKNOWN_GRAY, themed, current_theme

DEVICE_ROLE = Qt.ItemDataRole.UserRole + 1
TRIP_ROLE = Qt.ItemDataRole.UserRole + 2
ALIAS_ROLE = Qt.ItemDataRole.UserRole + 3
CHANNEL_ID_ROLE = Qt.ItemDataRole.UserRole + 4
CHANNEL_DATA_ROLE = Qt.ItemDataRole.UserRole + 5
GROUP_HEADER_ROLE = Qt.ItemDataRole.UserRole + 6
INTERFACE_ROLE = Qt.ItemDataRole.UserRole + 7
CONFIG_ROLE = Qt.ItemDataRole.UserRole + 1
STATUS_COLORS = {"on": GREEN, "off": OFF_RED, "busy": BUSY_ORANGE, "unknown": UNKNOWN_GRAY}


def compact_button(widget):
    """Keep short buttons at their natural size, not a share of spare width."""
    widget.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    return widget


class DeviceCardDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        if index.data(CHANNEL_ID_ROLE):
            return QSize(0, 55)
        if index.data(GROUP_HEADER_ROLE):
            return QSize(0, 83)
        return QSize(0, 112 if index.data(TRIP_ROLE) else 83)

    def _paint_channel(self, painter, option, data):
        title, mode, voltage, current, last = data
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.save()
        painter.setClipRect(option.rect, Qt.ClipOperation.IntersectClip)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        group = QRectF(option.rect).adjusted(1, 0, -1, 0)
        painter.setPen(QPen(QColor(themed("#3b495b")), 1))
        painter.setBrush(QColor(themed("#202c39")))
        painter.drawRect(group)
        # Connect rows visually to the group header; nested cards remain
        # individually selectable and keyboard accessible.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(themed("#202c39")))
        painter.drawRect(group.adjusted(1, -1, -1, -1 if last else 1))
        child = group.adjusted(8, 2, -8, -5 if last else -3)
        painter.setPen(QPen(QColor(themed("#79a8df" if selected else "#46576b")), 1))
        painter.setBrush(QColor(themed("#29405a" if selected else "#19212b")))
        painter.drawRoundedRect(child, 5, 5)
        base = QFont(option.font)
        strong = QFont(base)
        strong.setWeight(QFont.Weight.Bold)
        painter.setFont(strong)
        painter.setPen(QColor(themed(FG)))
        w = max(1, int(child.width()) - 48)
        painter.drawText(QRectF(child.left()+7, child.top()+4, w, 19),
                         Qt.AlignmentFlag.AlignVCenter,
                         QFontMetrics(strong).elidedText(title, Qt.TextElideMode.ElideRight, w))
        painter.setPen(QColor(themed(GREEN if mode in ("CV", "CC") else OFF_RED if mode == "TRIPPED" else MUTED)))
        painter.drawText(QRectF(child.right()-53, child.top()+4, 46, 19),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, mode)
        painter.setFont(base)
        painter.setPen(QColor(themed(BLUE)))
        painter.drawText(QRectF(child.left()+7, child.top()+24, child.width()/2-8, 17),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, voltage)
        painter.setPen(QColor(themed(GREEN)))
        painter.drawText(QRectF(child.left()+child.width()/2, child.top()+24, child.width()/2-7, 17),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, current)
        painter.restore()

    def paint(self, painter, option, index):
        channel = index.data(CHANNEL_DATA_ROLE)
        if channel:
            self._paint_channel(painter, option, channel)
            return
        data = index.data(DEVICE_ROLE)
        if not data:
            super().paint(painter, option, index)
            return
        model, port, status, kind, voltage, current = data
        alias = index.data(ALIAS_ROLE)
        title = alias or model
        ethernet = port.startswith("TCP://")
        endpoint = port.removeprefix("TCP://")
        interface = index.data(INTERFACE_ROLE) or "RS-232"
        subtitle = f"{model} · {endpoint}" if alias else endpoint if ethernet else f"{endpoint} · {interface}"
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hover = bool(option.state & QStyle.StateFlag.State_MouseOver)
        painter.save()
        # Clip custom drawing to the item even during a resize or a trip
        # badge/height transition. Never paint over adjacent cards.
        painter.setClipRect(option.rect, Qt.ClipOperation.IntersectClip)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        group_header = bool(index.data(GROUP_HEADER_ROLE))
        card = QRectF(option.rect).adjusted(1, 1, -1, 0 if group_header else -5)
        painter.setPen(QPen(QColor(themed("#79a8df" if selected else "#3b495b")), 1))
        painter.setBrush(QColor(themed("#29405a" if selected else "#293849" if hover else "#202c39")))
        painter.drawRoundedRect(card, 6, 6)
        if group_header:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(themed("#202c39")))
            painter.drawRect(card.adjusted(1, card.height()-8, -1, 1))
        trip = index.data(TRIP_ROLE)
        if trip:
            reason, detail, confirmed = trip
            basic = QFont(option.font)
            strong = QFont(basic)
            strong.setWeight(QFont.Weight.Bold)
            painter.setFont(strong)
            painter.setPen(QColor(themed(FG)))
            painter.drawText(QRectF(card.left()+8, card.top()+5, card.width()-78, 20),
                             Qt.AlignmentFlag.AlignVCenter,
                             QFontMetrics(strong).elidedText(title, Qt.TextElideMode.ElideRight, int(card.width()-78)))
            painter.setFont(basic)
            painter.setPen(QColor(themed(MUTED)))
            painter.drawText(QRectF(card.left()+8, card.top()+25, card.width()-16, 17),
                             Qt.AlignmentFlag.AlignVCenter,
                             QFontMetrics(basic).elidedText(subtitle, Qt.TextElideMode.ElideRight, int(card.width()-16)))
            badge = QRectF(card.right()-68, card.top()+7, 60, 18)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(themed("#3c2429")))
            painter.drawRoundedRect(badge, 8, 8)
            painter.setPen(QColor(themed(OFF_RED)))
            painter.setFont(strong)
            painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, "TRIPPED")
            panel = QRectF(card.left()+6, card.top()+44, card.width()-12, card.height()-50)
            painter.setBrush(QColor(themed("#3c2429")))
            painter.setPen(QPen(QColor(themed("#9c4649")), 1))
            painter.drawRoundedRect(panel, 6, 6)
            x, y = panel.left()+9, panel.top()+14
            shield = QPolygonF([QPointF(x+8,y), QPointF(x+17,y+4), QPointF(x+17,y+14),
                                QPointF(x+13,y+20), QPointF(x+8,y+23), QPointF(x+3,y+20),
                                QPointF(x,y+14), QPointF(x,y+4)])
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(themed(OFF_RED)), 2))
            painter.drawPolygon(shield)
            painter.drawLine(QPointF(x+8,y+6), QPointF(x+8,y+13))
            painter.drawPoint(QPointF(x+8,y+17))
            painter.setFont(strong)
            painter.setPen(QColor(themed(OFF_RED)))
            text_rect = QRectF(panel.left()+32, panel.top()+5, panel.width()-38, 32)
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter |
                             Qt.TextFlag.TextWordWrap, reason)
            painter.setFont(basic)
            painter.setPen(QColor(themed(FG if confirmed else OFF_RED)))
            painter.drawText(QRectF(panel.left()+8, panel.bottom()-19, panel.width()-16, 17),
                             Qt.AlignmentFlag.AlignCenter,
                             QFontMetrics(basic).elidedText(detail, Qt.TextElideMode.ElideRight, int(panel.width()-16)))
            painter.restore()
            return
        indicator = QRectF(card.right()-40, card.top()+9, 30, 30)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(themed(STATUS_COLORS[kind])))
        painter.drawEllipse(indicator)
        basic = QFont(option.font)
        title_font = QFont(basic)
        if basic.pointSizeF() > 0:
            title_font.setPointSizeF(basic.pointSizeF()+1)
        else:
            title_font.setPixelSize(max(1, basic.pixelSize())+2)
        title_font.setWeight(QFont.Weight.Bold)
        text_left = card.left()+8
        text_width = max(1, indicator.left()-text_left-6)
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        painter.setFont(title_font)
        painter.setPen(QColor(themed(FG)))
        painter.drawText(QRectF(text_left, card.top()+7, text_width, 21), align,
                         QFontMetrics(title_font).elidedText(title, Qt.TextElideMode.ElideRight, int(text_width)))
        painter.setFont(basic)
        painter.setPen(QColor(themed(MUTED)))
        painter.drawText(QRectF(text_left, card.top()+31, text_width, 17), align,
                         QFontMetrics(basic).elidedText(subtitle, Qt.TextElideMode.ElideRight, int(text_width)))
        painter.setPen(QColor(themed(STATUS_COLORS[kind])))
        fm = QFontMetrics(basic)
        right = card.right()-8
        gap = 4
        current_width = fm.horizontalAdvance(current)
        voltage_width = fm.horizontalAdvance(voltage)
        current_left = right-current_width
        voltage_left = current_left-gap-voltage_width
        status_width = max(1, voltage_left-gap-text_left)
        painter.drawText(QRectF(text_left, card.top()+51, status_width, 17), align,
                         fm.elidedText(status, Qt.TextElideMode.ElideRight, int(status_width)))
        painter.setPen(QColor(themed(BLUE if voltage != "—" else MUTED)))
        painter.drawText(QRectF(voltage_left, card.top()+51, voltage_width+1, 17), align, voltage)
        painter.setPen(QColor(themed(GREEN if current != "—" else MUTED)))
        painter.drawText(QRectF(current_left, card.top()+51, current_width+1, 17), align, current)
        painter.restore()


class OutputIndicator(QLabel):
    """A 30 px status lamp; retain the textual state for tooltips/accessibility."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(30, 30)
        self.setObjectName("outputIndicator")
        self.set_status("OUTPUT UNKNOWN", "unknown")

    def set_status(self, text, kind):
        if self.text() != text:
            self.setText(text)
            self.setToolTip(text)
            self.setAccessibleName(text)
        if self.property("state") != kind:
            self.setProperty("state", kind)
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(themed(STATUS_COLORS[self.property("state") or "unknown"])))
        painter.drawEllipse(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5))


class MetricLabel(QLabel):
    """Keep ordinary measurements large, fitting long values without clipping."""
    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setObjectName("metricValue")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._preferred_pixels = 25
        self._applied_pixels = None

    def set_preferred_pixels(self, pixels):
        self._preferred_pixels = pixels
        self._fit()

    def setText(self, text):
        if text != self.text():
            super().setText(text)
            self.setToolTip(text)
            self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        if not hasattr(self, "_preferred_pixels"):
            return
        pixels = self._preferred_pixels
        available = self.contentsRect().width()
        if available > 0:
            font = QFont(self.font())
            while pixels > 10:
                font.setPixelSize(pixels)
                if QFontMetrics(font).horizontalAdvance(self.text()) <= available:
                    break
                pixels -= 1
        if pixels != self._applied_pixels:
            self._applied_pixels = pixels
            # Preserve the global metric color, family, and weight in each theme.
            self.setStyleSheet(f"font-size: {pixels}px;")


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
    p.setPen(QColor(themed(FG if enabled else "#718194")))
    if name_width > 10:
        name_text = fm.elidedText(name, Qt.TextElideMode.ElideRight, max(0, name_width-gap))
        p.drawText(QRectF(rect.left(), rect.top(), name_width, rect.height()), align, name_text)
    left = rect.left()+name_width
    value_space = max(0, rect.right()-range_width-left)
    p.drawText(QRectF(left, rect.top(), value_space, rect.height()), align,
               fm.elidedText(values, Qt.TextElideMode.ElideRight, int(value_space)))
    if range_text:
        p.setPen(QColor(themed(MUTED if enabled else "#718194")))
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
        painter.fillRect(option.rect, QColor(themed("#35577c" if selected else "#253141")))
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
        if self._appearance == (text, kind, current_theme()):
            return
        self._appearance = (text, kind, current_theme())
        self.setText("OUTPUT")
        details = {"on": "Output is ON. Click to switch OFF.",
                   "off": "Output is OFF. Click to switch ON when enabled.",
                   "busy": f"Output control busy: {text}.",
                   "unknown": "Output state is unknown. Only OFF is allowed if enabled."}
        self.setAccessibleDescription(details[kind] + " Not an emergency stop.")
        self.setAccessibleName(f"OUTPUT — {details[kind]}")
        self.setProperty("action", kind)
        self.style().unpolish(self)
        self.style().polish(self)
        pixmap = QPixmap(42, 42)
        pixmap.fill(Qt.GlobalColor.transparent)
        p = QPainter(pixmap)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(themed(STATUS_COLORS[kind])), 3.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(QRectF(8, 8, 26, 26), 132*16, 276*16)
        p.drawLine(21, 4, 21, 19)
        p.end()
        self.setIcon(QIcon(pixmap))
        self.update()


def action_icon(action):
    """Small, high-DPI monochrome icons using the active theme."""
    icon = QIcon()
    normal_ink = "#f3f7fc" if action == "run" else FG
    for mode, ink in ((QIcon.Mode.Normal, normal_ink), (QIcon.Mode.Disabled, "#718194")):
        pixmap = QPixmap(32, 32)
        pixmap.setDevicePixelRatio(2)
        pixmap.fill(Qt.GlobalColor.transparent)
        p = QPainter(pixmap)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(themed(ink)), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        if action == "save":
            p.drawRoundedRect(QRectF(2, 2, 12, 12), 1, 1)
            p.drawRect(QRectF(5, 2, 6, 4))
            p.drawRect(QRectF(5, 9, 6, 5))
        elif action == "recall":
            p.drawLine(2, 4, 6, 4)
            p.drawLine(6, 4, 8, 6)
            p.drawLine(8, 6, 14, 6)
            p.drawLine(14, 6, 12, 13)
            p.drawLine(12, 13, 2, 13)
            p.drawLine(2, 13, 2, 4)
            p.drawLine(8, 2, 8, 10)
            p.drawLine(6, 8, 8, 10)
            p.drawLine(8, 10, 10, 8)
        elif action == "run":
            p.setBrush(QColor(themed(ink)))
            p.drawPolygon(QPolygonF([QPointF(4, 2.5), QPointF(13, 8), QPointF(4, 13.5)]))
        elif action == "stop":
            p.setBrush(QColor(themed(ink)))
            p.drawRoundedRect(QRectF(3, 3, 10, 10), 0.6, 0.6)
        elif action == "clear":
            p.drawLine(2, 4, 14, 4)
            p.drawLine(6, 2, 10, 2)
            p.drawLine(6, 2, 6, 4)
            p.drawLine(10, 2, 10, 4)
            p.drawLine(4, 4, 5, 14)
            p.drawLine(12, 4, 11, 14)
            p.drawLine(5, 14, 11, 14)
            p.drawLine(7, 6, 7, 11)
            p.drawLine(9, 6, 9, 11)
        elif action == "refresh":
            p.drawArc(QRectF(2.5, 2.5, 11, 11), 25*16, 145*16)
            p.drawArc(QRectF(2.5, 2.5, 11, 11), 205*16, 145*16)
            p.drawLine(12, 2, 13, 6)
            p.drawLine(13, 6, 9, 6)
            p.drawLine(4, 14, 3, 10)
            p.drawLine(3, 10, 7, 10)
        p.end()
        icon.addPixmap(pixmap, mode)
    return icon
