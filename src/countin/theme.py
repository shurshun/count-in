from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QStyle, QStyledItemDelegate


GREEN = QColor(48, 209, 88)
ORANGE = QColor(255, 159, 10)
ICE = QColor("#a3d9ff")
GRAPHITE_LANE = QColor("#101e2e")
MINT = QColor("#42d2a0")
AMBER = QColor("#f9b858")


class ChoiceDelegate(QStyledItemDelegate):
    """Keep the committed choice marked while the popup cursor moves."""

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.row() == self.parent().currentIndex():
            option.state |= QStyle.State_Selected
        elif option.state & QStyle.State_Selected:
            option.state &= ~QStyle.State_Selected
            option.state |= QStyle.State_MouseOver

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.data(Qt.AccessibleDescriptionRole) == "separator":
            size.setHeight(4)
        return size


def is_dark(app: QApplication) -> bool:
    scheme = app.styleHints().colorScheme()
    if scheme == Qt.ColorScheme.Unknown:
        return app.palette().window().color().lightness() < 128
    return scheme == Qt.ColorScheme.Dark


def luminance(c: QColor) -> float:
    """WCAG relative luminance, 0 for black, 1 for white."""
    def lin(v: float) -> float:
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(c.redF()) + 0.7152 * lin(c.greenF()) + 0.0722 * lin(c.blueF())


def contrast(a: QColor, b: QColor) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def window_color(dark: bool) -> QColor:
    return QColor("#101419" if dark else "#f5f5f7")


def accent_color(app: QApplication) -> QColor:
    """Graphite uses a fixed blue. Light mode follows the system accent when visible."""
    if is_dark(app):
        return QColor("#3585ff")
    c = app.palette().color(QPalette.Accent)
    if contrast(c, window_color(False)) < 1.6:
        c = QColor("#007aff")
    return c


def on_accent(app: QApplication) -> QColor:
    if is_dark(app):
        return QColor("#090e15")
    acc = accent_color(app)
    return QColor(255, 255, 255) if contrast(acc, QColor(255, 255, 255)) >= 3.0 else QColor(28, 28, 30)
