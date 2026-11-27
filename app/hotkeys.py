"""
ГОРЯЧИЕ КЛАВИШИ, НЕЗАВИСИМЫЕ ОТ РАСКЛАДКИ.

Обычные сочетания Qt привязаны к букве: на русской или казахской раскладке клавиша Q
даёт «Й» и сочетание "Q" не срабатывает. Здесь буквы и знаки определяются по
ФИЗИЧЕСКОЙ клавише (скан-коду), поэтому Q, W, E и т.д. работают на любой раскладке.
Остальные клавиши (стрелки, пробел, Home, цифровой блок) от раскладки не зависят.
"""
from PySide6.QtCore import QEvent, QKeyCombination, QObject, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QLineEdit, QTextEdit

# Скан-код (раскладка US) -> символ клавиши
_SCAN = {
    0x02: "1", 0x03: "2", 0x04: "3", 0x05: "4", 0x06: "5", 0x07: "6", 0x08: "7",
    0x09: "8", 0x0A: "9", 0x0B: "0", 0x0C: "-", 0x0D: "=",
    0x10: "Q", 0x11: "W", 0x12: "E", 0x13: "R", 0x14: "T", 0x15: "Y", 0x16: "U",
    0x17: "I", 0x18: "O", 0x19: "P", 0x1A: "[", 0x1B: "]",
    0x1E: "A", 0x1F: "S", 0x20: "D", 0x21: "F", 0x22: "G", 0x23: "H", 0x24: "J",
    0x25: "K", 0x26: "L", 0x27: ";", 0x28: "'", 0x29: "`", 0x2B: "\\",
    0x2C: "Z", 0x2D: "X", 0x2E: "C", 0x2F: "V", 0x30: "B", 0x31: "N", 0x32: "M",
    0x33: ",", 0x34: ".", 0x35: "/",
}
_MODS = Qt.ShiftModifier | Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier
# Сочетания, которые работают даже во время ввода текста в поле
_ALWAYS = {"Ctrl+S", "Ctrl+O"}


def _norm(key: str) -> str:
    return QKeySequence(key).toString()


class HotkeyFilter(QObject):
    """Фильтр событий приложения: ловит нажатия и вызывает действие по имени сочетания."""

    def __init__(self, window, bindings: dict, repeatable=()):
        """bindings: {"Shift+I": функция, ...}; repeatable — сочетания, которые повторяются
        при удержании клавиши (шаги по кадрам)."""
        super().__init__(window)
        self.window = window
        self.bindings = {}
        for key, fn in bindings.items():
            self.bindings[_norm(key)] = fn
        self.repeatable = {_norm(k) for k in repeatable}

    def candidates(self, e):
        mods = e.modifiers() & _MODS
        out = []
        sc = e.nativeScanCode()
        char = _SCAN.get(sc) if sc < 0x100 else None
        if char and not (e.modifiers() & Qt.KeypadModifier):
            out.append(QKeySequence(QKeyCombination(Qt.KeyboardModifier(mods),
                                                    Qt.Key(ord(char)))).toString())
        k = int(e.key())
        if k not in (0, int(Qt.Key_unknown), int(Qt.Key_Shift), int(Qt.Key_Control),
                     int(Qt.Key_Alt), int(Qt.Key_Meta)):
            try:
                key = Qt.Key(k)
            except ValueError:
                return out
            out.append(QKeySequence(e.keyCombination()).toString())
            # «*» и «+» набираются с Shift — пробуем и без него
            if mods & Qt.ShiftModifier and not (int(Qt.Key_A) <= k <= int(Qt.Key_Z)):
                rest = (mods & ~Qt.ShiftModifier) | (e.modifiers() & Qt.KeypadModifier)
                out.append(QKeySequence(QKeyCombination(Qt.KeyboardModifier(rest), key)).toString())
        return out

    def eventFilter(self, obj, e):
        if e.type() != QEvent.KeyPress:
            return False
        if QApplication.activeModalWidget() is not None or not self.window.isActiveWindow():
            return False
        names = self.candidates(e)
        name = next((n for n in names if n in self.bindings), None)
        if name is None:
            return False
        focus = QApplication.focusWidget()
        typing = isinstance(focus, (QLineEdit, QTextEdit, QAbstractSpinBox)) or (
            isinstance(focus, QComboBox) and focus.isEditable())
        if typing and name not in _ALWAYS:
            return False          # пусть буквы печатаются в поле
        if e.isAutoRepeat() and name not in self.repeatable:
            return True
        self.bindings[name]()
        return True
