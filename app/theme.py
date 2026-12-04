"""
ЕДИНЫЙ ВНЕШНИЙ ВИД НАРЕЗЧИКА.

Один набор цветов, шрифтов, отступов и кнопок для всего: экран нарезки, вкладки
«Сортировка», «TikTok / сценпак», «Spotify», диалоги и всплывающие подсказки.

Как пользоваться в коде (вместо своих setStyleSheet с цветами):
    btn.setProperty("kind", "primary")   # главная синяя кнопка
    btn.setProperty("kind", "chip")      # круглый фильтр-«таблетка»
    btn.setProperty("kind", "tab")       # вкладка в верхней полоске
    btn.setProperty("kind", "ghost")     # тихая кнопка без рамки
    lab.setProperty("role", "title")     # заголовок
    lab.setProperty("role", "hint")      # мелкая серая подсказка
    lab.setProperty("role", "muted")     # приглушённый текст
    lab.setProperty("role", "accent")    # синий акцентный текст
    w.setProperty("role", "card")        # панель-карточка (QLabel / QFrame / QWidget)
Цвета для HTML-текста и для setForeground — в словаре C (C["success"] и т. д.).

Файл самодостаточный (без импортов из app), поэтому его же копия лежит личным
плагином %APPDATA%\\Нарезчик\\plugins\\00_theme.py — так новый вид работает и в уже
установленной версии. Если тема уже применена такой же или более новой версии,
повторно она не ставится.
"""
import os
from pathlib import Path

THEME_VERSION = 1

# ---------------------------------------------------------------- цвета
C = {
    "bg":           "#15181e",   # фон окна
    "base":         "#0f1217",   # поля ввода, списки, таблицы
    "alt":          "#13161c",   # чередование строк
    "panel":        "#1c2029",   # карточки, шапки таблиц, меню
    "raised":       "#252b36",   # обычные кнопки
    "hover":        "#2e3542",
    "border":       "#2f3644",
    "border2":      "#3d4556",
    "text":         "#e3e7ed",
    "text2":        "#b4bcc8",
    "muted":        "#858d9a",
    "faint":        "#5f6775",
    "accent":       "#2d6cdf",   # главный синий
    "accent_hover": "#3b7cf0",
    "accent_press": "#2458b8",
    "accent_text":  "#8ab4ff",   # синий текст и ссылки
    "accent_soft":  "#1f3a66",   # мягкая синяя подложка
    "success":      "#6fd08c",
    "warning":      "#f0c060",
    "danger":       "#e06c6c",
    "purple":       "#b48cff",
}

FONT_FAMILY = "Segoe UI"
FONT_PT = 10          # основной размер текста
RADIUS = 6            # скругление кнопок и полей
RADIUS_BIG = 8        # скругление карточек и списков


def _icons_dir():
    """Маленькие SVG-стрелки и галочка для списков, счётчиков и флажков."""
    d = Path(os.environ.get("APPDATA", Path.home())) / "Нарезчик" / "theme"
    svgs = {
        "down.svg": f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
                    f'<path d="M1.5 3.5 5 7l3.5-3.5" fill="none" stroke="{C["text2"]}" stroke-width="1.6" '
                    f'stroke-linecap="round" stroke-linejoin="round"/></svg>',
        "up.svg":   f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">'
                    f'<path d="M1.5 6.5 5 3l3.5 3.5" fill="none" stroke="{C["text2"]}" stroke-width="1.6" '
                    f'stroke-linecap="round" stroke-linejoin="round"/></svg>',
        "check.svg": '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
                     '<path d="M2.5 6.2 5 8.6l4.5-5" fill="none" stroke="#ffffff" stroke-width="1.8" '
                     'stroke-linecap="round" stroke-linejoin="round"/></svg>',
        "dot.svg":  '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 12 12">'
                    '<circle cx="6" cy="6" r="2.6" fill="#ffffff"/></svg>',
    }
    try:
        d.mkdir(parents=True, exist_ok=True)
        for name, body in svgs.items():
            f = d / name
            if not f.exists() or f.read_text(encoding="utf-8") != body:
                f.write_text(body, encoding="utf-8")
        return d.as_posix()
    except OSError:
        return None


def stylesheet():
    c = dict(C)
    c["r"], c["R"] = RADIUS, RADIUS_BIG
    qss = """
QToolTip {{ background: {panel}; color: {text}; border: 1px solid {border2};
    border-radius: {r}px; padding: 5px 8px; }}

/* ---------- меню ---------- */
QMenuBar {{ background: {bg}; color: {text2}; padding: 2px 4px; }}
QMenuBar::item {{ background: transparent; padding: 4px 10px; border-radius: {r}px; }}
QMenuBar::item:selected {{ background: {hover}; color: {text}; }}
QMenu {{ background: {panel}; color: {text}; border: 1px solid {border2}; padding: 4px;
    border-radius: {R}px; }}
QMenu::item {{ padding: 6px 24px 6px 12px; border-radius: 5px; }}
QMenu::item:selected {{ background: {accent}; color: #ffffff; }}
QMenu::item:disabled {{ color: {faint}; }}
QMenu::separator {{ height: 1px; background: {border}; margin: 4px 8px; }}

/* ---------- кнопки ---------- */
QPushButton, QToolButton {{ background: {raised}; color: {text}; border: 1px solid {border};
    border-radius: {r}px; padding: 5px 12px; }}
QToolButton {{ padding: 4px 8px; }}
QPushButton:hover, QToolButton:hover {{ background: {hover}; border-color: {border2}; }}
QPushButton:pressed, QToolButton:pressed {{ background: {base}; }}
QPushButton:checked, QToolButton:checked {{ background: {accent}; border-color: {accent}; color: #ffffff; }}
QPushButton:disabled, QToolButton:disabled {{ background: {panel}; color: {faint}; border-color: {border}; }}
QPushButton:focus {{ border-color: {border2}; }}
QPushButton::menu-indicator, QToolButton::menu-indicator {{ image: none; width: 0; }}

QPushButton[kind="primary"] {{ background: {accent}; border-color: {accent}; color: #ffffff;
    font-weight: 600; padding: 6px 16px; }}
QPushButton[kind="primary"]:hover {{ background: {accent_hover}; border-color: {accent_hover}; }}
QPushButton[kind="primary"]:pressed {{ background: {accent_press}; }}
QPushButton[kind="primary"]:disabled {{ background: {raised}; border-color: {border}; color: {muted}; }}

QPushButton[kind="chip"] {{ border-radius: 12px; padding: 4px 12px; color: {text2}; }}
QPushButton[kind="chip"]:checked {{ background: {accent}; border-color: {accent_text}; color: #ffffff; }}

QPushButton[kind="tab"] {{ background: transparent; border: none; color: {text2};
    font-weight: 600; padding: 5px 16px; }}
QPushButton[kind="tab"]:hover {{ background: {hover}; color: {text}; }}
QPushButton[kind="tab"]:checked {{ background: {accent}; color: #ffffff; }}

QPushButton[kind="ghost"] {{ background: transparent; border-color: transparent; color: {text2}; }}
QPushButton[kind="ghost"]:hover {{ background: {hover}; color: {text}; }}

/* ---------- поля ввода ---------- */
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTimeEdit, QDateEdit {{
    background: {base}; color: {text}; border: 1px solid {border}; border-radius: {r}px;
    padding: 4px 8px; selection-background-color: {accent}; selection-color: #ffffff; }}
QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover, QSpinBox:hover, QDoubleSpinBox:hover,
QComboBox:hover {{ border-color: {border2}; }}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus,
QComboBox:focus, QComboBox:on {{ border-color: {accent}; }}
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{ color: {faint}; background: {panel}; }}
QComboBox {{ padding-right: 24px; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {panel}; color: {text}; border: 1px solid {border2};
    border-radius: {r}px; padding: 3px; outline: 0;
    selection-background-color: {accent}; selection-color: #ffffff; }}
QSpinBox, QDoubleSpinBox {{ padding-right: 20px; }}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    border: none; background: transparent; width: 18px; }}
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{ background: {hover}; }}

/* ---------- флажки ---------- */
QCheckBox, QRadioButton {{ color: {text}; spacing: 7px; background: transparent; }}
QCheckBox:disabled, QRadioButton:disabled {{ color: {faint}; }}
QCheckBox::indicator, QRadioButton::indicator {{ width: 15px; height: 15px; background: {base};
    border: 1px solid {border2}; }}
QCheckBox::indicator {{ border-radius: 4px; }}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{ border-color: {accent_text}; }}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {{ background: {accent}; border-color: {accent}; }}

/* ---------- вкладки ---------- */
QTabWidget::pane {{ border: 1px solid {border}; border-radius: {R}px; top: -1px; background: {bg}; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{ background: transparent; color: {text2}; padding: 6px 14px; margin-right: 2px;
    border: none; border-bottom: 2px solid transparent; }}
QTabBar::tab:hover:!selected {{ color: {text}; border-bottom-color: {border2}; }}
QTabBar::tab:selected {{ color: {text}; font-weight: 600; border-bottom-color: {accent}; }}
QTabBar::tab:disabled {{ color: {faint}; }}

/* ---------- списки и таблицы ---------- */
QAbstractItemView {{ background: {base}; alternate-background-color: {alt}; color: {text};
    border: 1px solid {border}; border-radius: {R}px; outline: 0;
    selection-background-color: {accent}; selection-color: #ffffff; }}
QTreeView::item, QTableView::item {{ padding: 3px 2px; }}
QTreeView::item:hover:!selected, QListView::item:hover:!selected {{ background: {panel}; }}
QTreeView::item:selected, QTableView::item:selected {{ background: {accent}; color: #ffffff; }}
QTreeView::branch:selected {{ background: {accent}; }}
QHeaderView {{ background: {panel}; border: none; }}
QHeaderView::section {{ background: {panel}; color: {text2}; border: none;
    border-right: 1px solid {border}; border-bottom: 1px solid {border};
    padding: 5px 6px; font-weight: 600; }}
QHeaderView::section:hover {{ color: {text}; }}
QTableCornerButton::section {{ background: {panel}; border: none; }}

/* ---------- полосы прокрутки ---------- */
QScrollBar:vertical {{ background: transparent; width: 11px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 11px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {border2}; border-radius: 3px; min-height: 30px; margin: 0 1px; }}
QScrollBar::handle:horizontal {{ background: {border2}; border-radius: 3px; min-width: 30px; margin: 1px 0; }}
QScrollBar::handle:hover {{ background: {faint}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: none; background: none; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QAbstractScrollArea::corner {{ background: transparent; }}

/* ---------- прогресс, ползунки ---------- */
QProgressBar {{ background: {base}; color: {text}; border: 1px solid {border}; border-radius: 5px;
    text-align: center; min-height: 14px; }}
QProgressBar::chunk {{ background: {accent}; border-radius: 4px; }}
QSlider::groove:horizontal {{ height: 4px; background: {border2}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {text}; border: 2px solid {accent}; width: 10px; height: 10px;
    margin: -5px 0; border-radius: 7px; }}
QSlider::handle:horizontal:hover {{ background: #ffffff; border-color: {accent_hover}; }}
QSlider::groove:vertical {{ width: 4px; background: {border2}; border-radius: 2px; }}
QSlider::add-page:vertical {{ background: {accent}; border-radius: 2px; }}
QSlider::handle:vertical {{ background: {text}; border: 2px solid {accent}; width: 10px; height: 10px;
    margin: 0 -5px; border-radius: 7px; }}

/* ---------- рамки, разделители, строка состояния ---------- */
QGroupBox {{ border: 1px solid {border}; border-radius: {R}px; margin-top: 14px; padding: 10px 8px 8px 8px; }}
QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left; left: 10px;
    padding: 0 4px; color: {text2}; font-weight: 600; }}
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:hover {{ background: {accent}; }}
QSplitter::handle:horizontal {{ width: 5px; }}
QSplitter::handle:vertical {{ height: 5px; }}
QStatusBar {{ background: {bg}; color: {muted}; }}
QStatusBar::item {{ border: none; }}

/* ---------- роли подписей и панелей ---------- */
QLabel[role="title"] {{ color: {text}; font-size: 15px; font-weight: 600; }}
QLabel[role="hint"] {{ color: {muted}; font-size: 12px; }}
QLabel[role="muted"] {{ color: {text2}; }}
QLabel[role="accent"] {{ color: {accent_text}; }}
QLabel[role="card"], QFrame[role="card"], QWidget[role="card"] {{ background: {panel};
    border: 1px solid {border}; border-radius: {R}px; padding: 8px 10px; }}
QFrame[role="banner"] {{ background: {accent_soft}; border: 1px solid {accent}; border-radius: {R}px; }}
QFrame[role="banner"] QLabel {{ color: #e8f0ff; background: transparent; border: none; }}
""".format(**c)
    icons = _icons_dir()
    if icons:
        qss += f"""
QComboBox::down-arrow {{ image: url("{icons}/down.svg"); width: 10px; height: 10px; }}
QComboBox::down-arrow:disabled {{ image: none; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url("{icons}/up.svg"); width: 9px; height: 9px; }}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url("{icons}/down.svg"); width: 9px; height: 9px; }}
QCheckBox::indicator:checked {{ image: url("{icons}/check.svg"); }}
QRadioButton::indicator:checked {{ image: url("{icons}/dot.svg"); }}
"""
    return qss


def palette():
    from PySide6.QtGui import QColor, QPalette
    pal = QPalette()
    roles = {
        QPalette.Window: C["bg"], QPalette.WindowText: C["text"],
        QPalette.Base: C["base"], QPalette.AlternateBase: C["alt"],
        QPalette.ToolTipBase: C["panel"], QPalette.ToolTipText: C["text"],
        QPalette.Text: C["text"], QPalette.Button: C["raised"],
        QPalette.ButtonText: C["text"], QPalette.BrightText: C["danger"],
        QPalette.Highlight: C["accent"], QPalette.HighlightedText: "#ffffff",
        QPalette.Link: C["accent_text"], QPalette.LinkVisited: C["purple"],
        QPalette.PlaceholderText: C["faint"],
        QPalette.Light: C["border2"], QPalette.Midlight: C["border"],
        QPalette.Mid: C["raised"], QPalette.Dark: C["base"], QPalette.Shadow: "#000000",
    }
    for role, col in roles.items():
        pal.setColor(role, QColor(col))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        pal.setColor(QPalette.Disabled, role, QColor(C["faint"]))
    return pal


def _patch_timeline():
    """Таймлайн рисуется вручную — подкрашиваем его цвета под общую тему."""
    try:
        from PySide6.QtGui import QColor
        from app import timeline
    except Exception:
        return
    t = getattr(timeline, "AETimeline", None)
    if t is None:
        return
    for name, col in {"C_BG": C["bg"], "C_PANEL": C["panel"], "C_HEADER": "#181c23",
                      "C_RULER": C["base"], "C_TICK": C["muted"], "C_TEXT": C["text2"],
                      "C_DIM": C["muted"], "C_HEAD": "#4d8dff"}.items():
        if hasattr(t, name):
            setattr(t, name, QColor(col))


def apply(app=None):
    """Поставить тему на всё приложение. Можно вызывать сколько угодно раз."""
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication
    app = app or QApplication.instance()
    if app is None:
        return False
    have = app.property("narezchik_theme")
    if have is not None and int(have) >= THEME_VERSION:
        return False
    app.setStyle("Fusion")
    app.setPalette(palette())
    f = QFont(FONT_FAMILY, FONT_PT)
    f.setHintingPreference(QFont.PreferNoHinting)
    app.setFont(f)
    app.setStyleSheet(stylesheet())
    _patch_timeline()
    app.setProperty("narezchik_theme", THEME_VERSION)
    return True


def mark(widget, **props):
    """mark(btn, kind="primary") — задать роль и сразу перерисовать виджет."""
    for k, v in props.items():
        widget.setProperty(k, v)
    st = widget.style()
    st.unpolish(widget)
    st.polish(widget)
    widget.update()
    return widget


def polish(window):
    """Подогнать экран нарезки (главное окно) под тему: роли кнопок, полоска обновления."""
    def get(name):
        return getattr(window, name, None)
    for name in ("export_btn", "add_range_btn"):   # главные действия — синие
        b = get(name)
        if b is not None and not b.property("kind"):
            mark(b, kind="primary")
    banner = get("upd_banner")
    if banner is not None:
        banner.setStyleSheet("")
        mark(banner, role="banner")
    tl = get("timeline")
    if tl is not None:
        tl.update()


def setup(window):
    """Вход для загрузчика личных плагинов (копия файла в папке plugins)."""
    apply()
    polish(window)
