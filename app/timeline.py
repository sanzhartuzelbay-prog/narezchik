"""
ТАЙМЛАЙН в стиле After Effects.

Сверху вниз:
  навигатор      — весь фильм в миниатюре, рамка = видимая часть (тяните, чтобы листать)
  линейка        — таймкоды; клик/перетаскивание = переход
  рабочая область — выбранный отрезок (как Work Area в AE), края можно тянуть
  «Фильм»        — слой фильма с маркерами отметок (ScenePack 01, 02…)
  «Сценпак»      — собранные планы

Колесо — прокрутка, Alt/Ctrl + колесо — масштаб (как в AE).
Все времена — секунды (шкала движка нарезки).
"""
import math
import time

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QMenu, QToolTip, QWidget


def timecode(t: float, fps: float) -> str:
    """Секунды -> таймкод AE: 0:00:37:08 (кадр внутри секунды)."""
    if t < 0:
        t = 0.0
    s = int(t + 1e-6)
    f = int((t - s) * fps + 1e-3)
    fmax = max(1, int(round(fps)))
    if f >= fmax:
        f = fmax - 1
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}:{f:02d}"


class AETimeline(QWidget):
    seekRequested = Signal(float, bool)       # время, точно (False — быстро, пока тянут)
    rangeChanged = Signal(object, object)     # начало, конец (сек или None)
    rangeEditStarted = Signal()               # начали тянуть [ ] или рабочую область
    rangeEditFinished = Signal()              # отпустили мышь
    markClicked = Signal(int)
    markDeleteRequested = Signal(int)
    shotClicked = Signal(int)
    shotDoubleClicked = Signal(int)
    shotDeleteRequested = Signal(int)
    shotTrimStarted = Signal(int)             # начали тянуть край плана
    shotTrimmed = Signal(int, float, float)   # план, начало, конец — после отпускания мыши

    # --- размеры ---
    HEADER_W = 150
    NAV_H = 14
    RULER_H = 26
    WORK_H = 12
    TRACK_H = 28
    GAP = 3
    RIGHT_PAD = 10

    # --- цвета (тёмная тема как в AE) ---
    C_BG = QColor("#232323")
    C_PANEL = QColor("#2c2c2c")
    C_HEADER = QColor("#262626")
    C_RULER = QColor("#1d1d1d")
    C_TICK = QColor("#8a8a8a")
    C_TEXT = QColor("#c8c8c8")
    C_DIM = QColor("#7a7a7a")
    C_HEAD = QColor("#4d8dff")           # плейхед (синий, как в AE)
    C_WORK = QColor("#6a6a6a")
    C_WORK_EDGE = QColor("#b0b0b0")
    C_FILM = QColor("#4f8c96")           # метка слоя «Aqua»
    C_MARK = QColor("#e8c34a")
    C_BRACKET = QColor("#ff4d4d")        # скобки [ ] начала и конца отрезка
    C_BRACKET_HOT = QColor("#ff9a9a")    # скобка, которую тянут
    C_SHOTS = [QColor("#a8505a"), QColor("#5a7ea8"), QColor("#7aa35a"),
               QColor("#a8845a"), QColor("#8a5aa8"), QColor("#5aa89a")]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.duration = 0.0
        self.fps = 25.0
        self.position = 0.0
        self.view_start = 0.0
        self.view_len = 1.0
        self.in_t = None
        self.out_t = None
        self.marks = []          # [время]
        self.shots = []          # [(начало, конец, имя)]
        self.selected_shot = -1
        self.film_name = "Фильм"
        self._drag = None        # что тянем: "scrub" | "nav" | "in" | "out" | "work"
        self._hold_t = None      # пока плеер идёт к этому времени, курсор стоит здесь
        self._hold_until = 0.0
        self._drag_ref = 0.0
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.NoFocus)
        h = (self.NAV_H + self.RULER_H + self.WORK_H + 2 * (self.TRACK_H + self.GAP) + 8)
        self.setMinimumHeight(h)
        self.setMaximumHeight(h + 10)

    # ==================================================================
    #  Данные
    # ==================================================================
    def set_media(self, duration, fps, name="Фильм"):
        self.duration = max(0.0, duration)
        self.fps = fps or 25.0
        self.film_name = name
        self.zoom_fit()

    def hold_position(self, t):
        """Сразу показать курсор в t и не дёргать его, пока плеер туда не дойдёт."""
        self.position = t
        self._hold_t = t
        self._hold_until = time.monotonic() + 1.5
        self.update()

    def set_position(self, t, follow=False):
        # пока тянут мышью — курсор следует за мышью, а не за плеером
        if self._drag == "scrub":
            return
        if self._hold_t is not None:
            close = abs(t - self._hold_t) < 0.75 / self.fps
            if not close and time.monotonic() < self._hold_until:
                return
            self._hold_t = None
        self.position = t
        if follow and self.duration:
            # как в AE: при воспроизведении вид перелистывается за плейхедом
            if t > self.view_start + self.view_len or t < self.view_start:
                self.view_start = t - self.view_len * 0.05
                self._clamp_view()
        self.update()

    def set_range(self, in_t, out_t):
        self.in_t, self.out_t = in_t, out_t
        self.update()

    def set_marks(self, marks):
        self.marks = list(marks)
        self.update()

    def set_shots(self, shots, selected=-1):
        self.shots = list(shots)
        self.selected_shot = selected
        self.update()

    # ==================================================================
    #  Масштаб
    # ==================================================================
    def _min_len(self):
        return max(0.2, 30.0 / self.fps)

    def _clamp_view(self):
        if self.duration <= 0:
            self.view_start, self.view_len = 0.0, 1.0
            return
        self.view_len = max(self._min_len(), min(self.duration, self.view_len))
        self.view_start = max(0.0, min(self.duration - self.view_len, self.view_start))

    def zoom_fit(self):
        self.view_start, self.view_len = 0.0, max(self.duration, 1.0)
        self._clamp_view()
        self.update()

    def zoom(self, factor, anchor=None):
        """factor < 1 — приблизить. anchor — время, которое остаётся на месте."""
        if not self.duration:
            return
        if anchor is None:
            anchor = self.position
        rel = (anchor - self.view_start) / self.view_len if self.view_len else 0.5
        rel = min(1.0, max(0.0, rel))
        self.view_len *= factor
        self._clamp_view()
        self.view_start = anchor - rel * self.view_len
        self._clamp_view()
        self.update()

    def zoom_in(self):
        self.zoom(0.5)

    def zoom_out(self):
        self.zoom(2.0)

    # ==================================================================
    #  Геометрия
    # ==================================================================
    def _cx0(self):
        return self.HEADER_W

    def _cw(self):
        return max(10, self.width() - self.HEADER_W - self.RIGHT_PAD)

    def _x(self, t):
        return self._cx0() + (t - self.view_start) / self.view_len * self._cw()

    def _t(self, x):
        return self.view_start + (x - self._cx0()) / self._cw() * self.view_len

    def _rows(self):
        y = 0
        nav = QRectF(self._cx0(), y + 2, self._cw(), self.NAV_H - 4)
        y += self.NAV_H
        ruler = QRectF(0, y, self.width(), self.RULER_H)
        y += self.RULER_H
        work = QRectF(0, y, self.width(), self.WORK_H)
        y += self.WORK_H + 4
        film = QRectF(0, y, self.width(), self.TRACK_H)
        y += self.TRACK_H + self.GAP
        pack = QRectF(0, y, self.width(), self.TRACK_H)
        return nav, ruler, work, film, pack

    def _snap(self, t):
        """К сетке кадров."""
        return round(t * self.fps) / self.fps

    # ==================================================================
    #  Рисование
    # ==================================================================
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, False)
        p.fillRect(self.rect(), self.C_BG)
        nav, ruler, work, film, pack = self._rows()
        cx0, cw = self._cx0(), self._cw()
        small = QFont(self.font())
        small.setPointSizeF(max(7.0, self.font().pointSizeF() - 1))

        # ----- левая колонка (как панель слоёв в AE) -----
        p.fillRect(QRectF(0, 0, self.HEADER_W, self.height()), self.C_HEADER)
        big = QFont("Segoe UI", 15)
        big.setBold(True)
        p.setFont(big)
        p.setPen(self.C_HEAD)
        p.drawText(QRectF(8, 0, self.HEADER_W - 10, self.NAV_H + self.RULER_H),
                   Qt.AlignLeft | Qt.AlignVCenter, timecode(self.position, self.fps))
        p.setFont(small)
        p.setPen(self.C_DIM)
        p.drawText(QRectF(8, self.NAV_H + self.RULER_H - 4, self.HEADER_W - 10, self.WORK_H + 6),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   f"кадр {int(round(self.position * self.fps))} · {self.fps:.3f} к/с")
        for rect, label, color in ((film, self.film_name, self.C_FILM),
                                   (pack, "Сценпак", self.C_SHOTS[0])):
            p.fillRect(QRectF(4, rect.top(), self.HEADER_W - 8, rect.height()), self.C_PANEL)
            p.fillRect(QRectF(4, rect.top(), 4, rect.height()), color)
            p.setPen(self.C_TEXT)
            p.drawText(QRectF(14, rect.top(), self.HEADER_W - 22, rect.height()),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       p.fontMetrics().elidedText(label, Qt.ElideMiddle, self.HEADER_W - 22))

        if self.duration <= 0:
            p.setPen(self.C_DIM)
            p.drawText(QRectF(cx0, 0, cw, self.height()), Qt.AlignCenter,
                       "Откройте фильм (Ctrl+O) или перетащите его в окно")
            p.end()
            return

        p.save()
        p.setClipRect(QRectF(cx0, 0, cw + self.RIGHT_PAD, self.height()))

        # ----- навигатор -----
        p.fillRect(nav, self.C_RULER)
        a = nav.left() + nav.width() * self.view_start / self.duration
        b = nav.left() + nav.width() * (self.view_start + self.view_len) / self.duration
        p.fillRect(QRectF(a, nav.top(), max(3.0, b - a), nav.height()), QColor("#555555"))
        p.setPen(QPen(QColor("#9a9a9a"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRect(QRectF(a, nav.top(), max(3.0, b - a), nav.height()))
        hx = nav.left() + nav.width() * self.position / self.duration
        p.setPen(QPen(self.C_HEAD, 1))
        p.drawLine(QPointF(hx, nav.top()), QPointF(hx, nav.bottom()))

        # ----- линейка -----
        p.fillRect(QRectF(cx0, ruler.top(), cw + self.RIGHT_PAD, ruler.height()), self.C_RULER)
        self._draw_ticks(p, ruler, small)

        # ----- рабочая область (отрезок) -----
        p.fillRect(QRectF(cx0, work.top(), cw + self.RIGHT_PAD, work.height()), QColor("#1f1f1f"))
        if self.in_t is not None or self.out_t is not None:
            wa = self._x(self.in_t if self.in_t is not None else 0.0)
            wb = self._x(self.out_t + 1 / self.fps if self.out_t is not None else self.duration)
            r = QRectF(wa, work.top() + 2, max(2.0, wb - wa), work.height() - 4)
            p.fillRect(r, self.C_WORK)
            p.fillRect(QRectF(wa, work.top(), 3, work.height()), self.C_WORK_EDGE)
            p.fillRect(QRectF(wb - 3, work.top(), 3, work.height()), self.C_WORK_EDGE)

        # ----- дорожка фильма (целиком; отрезок показывают скобки [ ]) -----
        fa, fb = self._x(0.0), self._x(self.duration)
        bar = QRectF(fa, film.top() + 2, fb - fa, film.height() - 4)
        p.fillRect(bar, self.C_FILM)
        p.setFont(small)
        p.setPen(QColor("#e8f4f6"))
        p.drawText(QRectF(max(fa, cx0) + 6, film.top(), 400, film.height()),
                   Qt.AlignLeft | Qt.AlignVCenter, self.film_name)
        self._draw_marks(p, film, small)
        self._draw_brackets(p, film)

        # ----- дорожка сценпака -----
        for i, (s, e, name) in enumerate(self.shots):
            xa, xb = self._x(s), self._x(e)
            if xb < cx0 or xa > cx0 + cw:
                continue
            r = QRectF(xa, pack.top() + 2, max(2.0, xb - xa - 1), pack.height() - 4)
            p.fillRect(r, self.C_SHOTS[i % len(self.C_SHOTS)])
            if i == self.selected_shot:
                p.setPen(QPen(QColor("#ffffff"), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRect(r.adjusted(1, 1, -1, -1))
            # подпись — в видимой части плана (даже если его начало за краем)
            vis = r.intersected(QRectF(cx0, r.top(), cw, r.height()))
            if vis.width() > 30:
                p.setPen(QColor("#f2f2f2"))
                p.drawText(vis.adjusted(4, 0, -2, 0), Qt.AlignLeft | Qt.AlignVCenter,
                           p.fontMetrics().elidedText(name, Qt.ElideRight, int(vis.width() - 6)))

        # ----- плейхед -----
        x = self._x(self.position)
        p.setPen(QPen(self.C_HEAD, 1))
        p.drawLine(QPointF(x, ruler.top()), QPointF(x, self.height()))
        p.setBrush(self.C_HEAD)
        p.setPen(Qt.NoPen)
        head = QPolygonF([QPointF(x - 6, ruler.top() + 6), QPointF(x + 6, ruler.top() + 6),
                          QPointF(x + 6, ruler.bottom() - 6), QPointF(x, ruler.bottom()),
                          QPointF(x - 6, ruler.bottom() - 6)])
        p.drawPolygon(head)
        p.restore()
        p.end()

    def _draw_ticks(self, p, ruler, font):
        cx0, cw = self._cx0(), self._cw()
        pps = cw / self.view_len
        fd = 1.0 / self.fps
        steps = [fd, 2 * fd, 5 * fd, 10 * fd, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600,
                 900, 1800, 3600]
        major = next((s for s in steps if s * pps >= 95), steps[-1])
        minor = None
        for div in (10, 5, 4, 2):
            m = major / div
            if m >= fd * 0.999 and m * pps >= 9:
                minor = m
                break
        p.setFont(font)
        t0 = self.view_start
        t1 = self.view_start + self.view_len
        if minor:
            p.setPen(QPen(QColor("#555555"), 1))
            k = math.floor(t0 / minor)
            while k * minor <= t1:
                x = self._x(k * minor)
                p.drawLine(QPointF(x, ruler.bottom() - 5), QPointF(x, ruler.bottom()))
                k += 1
        k = math.floor(t0 / major)
        while k * major <= t1 + major:
            t = k * major
            x = self._x(t)
            p.setPen(QPen(self.C_TICK, 1))
            p.drawLine(QPointF(x, ruler.bottom() - 11), QPointF(x, ruler.bottom()))
            p.setPen(self.C_TEXT)
            label = timecode(t, self.fps) if major < 1 else timecode(t, self.fps)[:-3]
            p.drawText(QRectF(x + 3, ruler.top(), 120, ruler.height() - 9),
                       Qt.AlignLeft | Qt.AlignVCenter, label)
            k += 1

    def _bracket_x(self):
        """x скобок: [ — начало первого кадра, ] — конец последнего кадра отрезка."""
        xa = self._x(self.in_t) if self.in_t is not None else None
        xb = self._x(self.out_t + 1 / self.fps) if self.out_t is not None else None
        return xa, xb

    def _draw_brackets(self, p, film):
        xa, xb = self._bracket_x()
        top, bot = film.top() + 1, film.bottom() - 1
        arm = 9            # длина «усиков» скобки
        w = 3              # толщина
        hot = self._drag in ("in", "out")
        for x, side in ((xa, 1), (xb, -1)):   # side: 1 — «[», −1 — «]»
            if x is None:
                continue
            color = self.C_BRACKET_HOT if hot and (
                (side == 1) == (self._drag == "in")) else self.C_BRACKET
            vx = x if side == 1 else x - w
            hx = x if side == 1 else x - arm
            parts = [QRectF(vx, top, w, bot - top), QRectF(hx, top, arm, w),
                     QRectF(hx, bot - w, arm, w)]
            p.setPen(Qt.NoPen)
            # тёмная обводка, чтобы скобку было видно на голубой дорожке
            p.setBrush(QColor(0, 0, 0, 170))
            for r in parts:
                p.drawRect(r.adjusted(-1, -1, 1, 1))
            p.setBrush(color)
            for r in parts:
                p.drawRect(r)

    def _bracket_hit(self, pos):
        """«in» / «out», если курсор на скобке на дорожке фильма."""
        _, _, _, film, _ = self._rows()
        if not film.contains(pos):
            return None
        xa, xb = self._bracket_x()
        da = abs(pos.x() - xa) if xa is not None else 1e9
        db = abs(pos.x() - xb) if xb is not None else 1e9
        if min(da, db) > 8:
            return None
        return "in" if da <= db else "out"

    def _draw_marks(self, p, film, font):
        p.setFont(font)
        for i, t in enumerate(self.marks):
            x = self._x(t)
            if x < self._cx0() - 2 or x > self._cx0() + self._cw() + 2:
                continue
            p.setPen(Qt.NoPen)
            p.setBrush(self.C_MARK)
            y = film.bottom() - 2
            p.drawPolygon(QPolygonF([QPointF(x - 5, y), QPointF(x + 5, y), QPointF(x, y - 8)]))
            p.setPen(QPen(self.C_MARK, 1))
            p.drawLine(QPointF(x, film.top() + 2), QPointF(x, y - 8))
            p.setPen(QColor("#fff3c4"))
            p.drawText(QRectF(x + 4, film.top() + 1, 90, 14), Qt.AlignLeft | Qt.AlignTop,
                       f"ScenePack {i + 1:02d}")

    # ==================================================================
    #  Поиск объектов под курсором
    # ==================================================================
    def _mark_at(self, pos):
        _, _, _, film, _ = self._rows()
        if not film.contains(pos):
            return -1
        best, best_d = -1, 6.0
        for i, t in enumerate(self.marks):
            d = abs(self._x(t) - pos.x())
            if d < best_d:
                best, best_d = i, d
        return best

    def _shot_edge_hit(self, pos):
        """(номер плана, "start"|"end"), если курсор на краю плана на дорожке сценпака."""
        _, _, _, _, pack = self._rows()
        if not pack.contains(pos):
            return None
        best, best_d = None, 7.0
        for i, (a, b, _) in enumerate(self.shots):
            for edge, t in (("start", a), ("end", b)):
                d = abs(self._x(t) - pos.x())
                # если план совсем узкий — край, ближе к которому курсор
                if d < best_d or (d == best_d and best and best[0] == i):
                    best, best_d = (i, edge), d
        return best

    def _trim_limits(self, i):
        """Куда можно тянуть края плана i: не залезая на соседние планы."""
        a, b, _ = self.shots[i]
        lo, hi = 0.0, self.duration
        for j, (s2, e2, _) in enumerate(self.shots):
            if j == i:
                continue
            if e2 <= a + 1e-6:
                lo = max(lo, e2)
            if s2 >= b - 1e-6:
                hi = min(hi, s2)
        return lo, hi

    def _drag_trim(self, t):
        i, edge = self._trim
        fd = 1.0 / self.fps
        t = self._snap(t)
        a, b, name = self.shots[i]
        lo, hi = self._trim_lim
        if edge == "start":
            a = max(lo, min(t, b - fd))          # минимум 1 кадр
            show = a
        else:
            b = min(hi, max(t, a + fd))
            show = b - fd                         # последний кадр плана
        self.shots[i] = (a, b, name)
        self.position = show
        self.update()
        self.seekRequested.emit(show, False)
        gp = self.mapToGlobal(QPoint(int(self._x(show)), int(self._rows()[4].bottom())))
        QToolTip.showText(gp, f"{name}: {timecode(a, self.fps)} → {timecode(b, self.fps)} "
                              f"({b - a:.2f} с)", self)

    def _shot_at(self, pos):
        _, _, _, _, pack = self._rows()
        if not pack.contains(pos):
            return -1
        t = self._t(pos.x())
        for i, (s, e, _) in enumerate(self.shots):
            if s <= t < e:
                return i
        return -1

    def _work_hit(self, pos):
        _, _, work, _, _ = self._rows()
        if not work.contains(pos) or (self.in_t is None and self.out_t is None):
            return None
        wa = self._x(self.in_t if self.in_t is not None else 0.0)
        wb = self._x(self.out_t + 1 / self.fps if self.out_t is not None else self.duration)
        if abs(pos.x() - wa) <= 6:
            return "in"
        if abs(pos.x() - wb) <= 6:
            return "out"
        if wa < pos.x() < wb:
            return "work"
        return None

    # ==================================================================
    #  Мышь
    # ==================================================================
    def mousePressEvent(self, e):
        if not self.duration or e.position().x() < self._cx0():
            return
        pos = e.position()
        nav, ruler, work, film, pack = self._rows()
        if e.button() == Qt.RightButton:
            self._context_menu(pos, e.globalPosition().toPoint())
            return
        if e.button() != Qt.LeftButton:
            return
        if pos.y() < self.NAV_H:
            self._drag = "nav"
            self._nav_to(pos.x())
            return
        edge = self._shot_edge_hit(pos)
        if edge:
            self._drag = "trim"
            self._trim = edge
            self._trim_lim = self._trim_limits(edge[0])
            self._trim_orig = self.shots[edge[0]]
            self.selected_shot = edge[0]
            self.shotTrimStarted.emit(edge[0])
            self.update()
            return
        hit = self._bracket_hit(pos) or self._work_hit(pos)
        if hit:
            self._drag = hit
            self._drag_ref = self._t(pos.x())
            self._drag_range = (self.in_t, self.out_t)
            self.rangeEditStarted.emit()
            self.update()
            return
        m = self._mark_at(pos)
        if m >= 0:
            self.markClicked.emit(m)
            return
        s = self._shot_at(pos)
        if s >= 0:
            self.selected_shot = s
            self.update()
            self.shotClicked.emit(s)
            return
        self._drag = "scrub"
        self._scrub_to(pos.x(), final=False)

    def mouseDoubleClickEvent(self, e):
        pos = e.position()
        if pos.y() < self.NAV_H:
            self.zoom_fit()
            return
        s = self._shot_at(pos)
        if s >= 0:
            self.shotDoubleClicked.emit(s)

    def mouseMoveEvent(self, e):
        pos = e.position()
        if not self.duration:
            return
        t = self._clamp_t(self._t(pos.x()))
        if self._drag == "nav":
            self._nav_to(pos.x())
        elif self._drag == "scrub":
            self._scrub_to(pos.x(), final=False)
        elif self._drag in ("in", "out", "work"):
            self._drag_work(t)
        elif self._drag == "trim":
            self._drag_trim(t)
        elif pos.x() >= self._cx0():
            # подсказки и курсор
            bracket = self._bracket_hit(pos)
            edge = self._shot_edge_hit(pos)
            hit = bracket or self._work_hit(pos) or ("in" if edge else None)
            self.setCursor(Qt.SizeHorCursor if hit in ("in", "out") else
                           Qt.OpenHandCursor if hit == "work" else Qt.ArrowCursor)
            m = self._mark_at(pos)
            s = self._shot_at(pos)
            if edge and not bracket:
                a, b, name = self.shots[edge[0]]
                tip = (f"{name}: {'начало' if edge[1] == 'start' else 'конец'} · "
                       f"{timecode(a if edge[1] == 'start' else b, self.fps)}\n"
                       f"Тяните, чтобы сделать план длиннее или короче")
            elif bracket:
                t_b = self.in_t if bracket == "in" else self.out_t
                tip = (f"{'Начало [' if bracket == 'in' else 'Конец ]'} · "
                       f"{timecode(t_b, self.fps)}\nТяните, чтобы сдвинуть")
            elif m >= 0:
                tip = f"ScenePack {m + 1:02d} · {timecode(self.marks[m], self.fps)}\nПКМ — удалить"
            elif s >= 0:
                a, b, name = self.shots[s]
                tip = (f"{name}: {timecode(a, self.fps)} → {timecode(b, self.fps)} "
                       f"({b - a:.2f} с)\nКрая можно тянуть · двойной щелчок — просмотр, "
                       f"ПКМ — меню")
            else:
                tip = timecode(t, self.fps)
            QToolTip.showText(e.globalPosition().toPoint(), tip, self)

    def mouseReleaseEvent(self, e):
        drag, self._drag = self._drag, None
        if drag == "scrub":
            self._scrub_to(e.position().x(), final=True)
        elif drag == "trim":
            i = self._trim[0]
            a, b, _ = self.shots[i]
            show = self.position
            self._hold_t = show
            self._hold_until = time.monotonic() + 1.5
            self.seekRequested.emit(show, True)
            QToolTip.hideText()
            self.update()
            if (a, b) != self._trim_orig[:2]:
                self.shotTrimmed.emit(i, a, b)
        elif drag in ("in", "out", "work"):
            if drag in ("in", "out"):
                self._show_edge(drag, final=True)
            self.update()
            self.rangeEditFinished.emit()

    def _show_edge(self, which, final):
        """Пока тянут скобку — на экране кадр под ней (как подрезка слоя в AE)."""
        t = self.in_t if which == "in" else self.out_t
        if t is None:
            return
        self.position = t
        if final:
            self._hold_t = t
            self._hold_until = time.monotonic() + 1.5
        self.seekRequested.emit(t, final)

    def _scrub_to(self, x, final):
        """Курсор — сразу под мышь (по кадрам), плееру — запрос перехода."""
        fd = 1.0 / self.fps
        t = self._clamp_t(math.floor(self._t(x) * self.fps + 1e-6) / self.fps)
        t = min(t, max(0.0, self.duration - fd))
        self.position = t
        if final:
            self._hold_t = t
            self._hold_until = time.monotonic() + 1.5
        self.update()
        self.seekRequested.emit(t, final)

    def wheelEvent(self, e):
        if not self.duration:
            return
        delta = e.angleDelta().y() or e.angleDelta().x()
        if e.modifiers() & (Qt.AltModifier | Qt.ControlModifier):
            anchor = self._t(e.position().x()) if e.position().x() >= self._cx0() else None
            self.zoom(0.8 if delta > 0 else 1.25, anchor)
        else:
            self.view_start -= delta / 120 * self.view_len * 0.1
            self._clamp_view()
            self.update()

    # ---------- вспомогательное ----------
    def _clamp_t(self, t):
        return max(0.0, min(self.duration, t))

    def _nav_to(self, x):
        nav = self._rows()[0]
        t = (x - nav.left()) / nav.width() * self.duration
        self.view_start = t - self.view_len / 2
        self._clamp_view()
        self.update()

    def _drag_work(self, t):
        t = self._snap(t)
        a, b = self._drag_range
        fd = 1.0 / self.fps
        if self._drag == "in":
            a = min(t, b) if b is not None else t
        elif self._drag == "out":
            # правый край рабочей области = конец последнего кадра
            b = max(t - fd, a) if a is not None else t - fd
        else:
            shift = t - self._snap(self._drag_ref)
            a0 = a if a is not None else 0.0
            b0 = b if b is not None else self.duration - fd
            shift = max(-a0, min(self.duration - fd - b0, shift))
            a, b = a0 + shift, b0 + shift
        self.in_t, self.out_t = a, b
        self.update()
        self.rangeChanged.emit(a, b)
        if self._drag in ("in", "out"):
            self._show_edge(self._drag, final=False)

    def _context_menu(self, pos, gpos):
        m = self._mark_at(pos)
        s = self._shot_at(pos)
        if m < 0 and s < 0:
            return
        menu = QMenu(self)
        if m >= 0:
            menu.addAction(f"Перейти к ScenePack {m + 1:02d}", lambda: self.markClicked.emit(m))
            menu.addAction("Удалить отметку", lambda: self.markDeleteRequested.emit(m))
        if s >= 0:
            name = self.shots[s][2]
            menu.addAction(f"Просмотреть «{name}»", lambda: self.shotDoubleClicked.emit(s))
            menu.addAction(f"Удалить «{name}»", lambda: self.shotDeleteRequested.emit(s))
        menu.exec(gpos)
