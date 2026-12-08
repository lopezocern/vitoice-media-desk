"""视频切割页面：拖拽/选择文件 -> 逐个设置时间段 -> 批量切割，实时进度。

对应 legacy `video_music/FFmpeg_cut.py`，收拢进桌面台（阶段二）。
支持「精确重编码」与「快速流复制」两种方式；每个文件可设多个时间段，
每段时间输出 `源名_<i>.<ext>`。
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFileDialog, QFormLayout, QFrame,
    QHBoxLayout, QInputDialog, QLabel, QMessageBox, QProgressBar,
    QPushButton, QScrollArea, QSlider, QSpinBox, QToolButton, QVBoxLayout,
    QWidget,
)

from .. import env as appenv
from .. import state
from ..config import CRF_BY_SPEED, PRESET_BY_SPEED, AppConfig
from ..task import CANCELLED, RUNNING, SUCCESS, CutTask, TaskPool
from .compression import VIDEO_EXTS, _crf_tag, human_size
from .timefield import TimeField, fmt_secs, parse_ts
from .widgets import (
    DropBox, HelpLabel, OutputDirRow, Segmented, _COLOR_OK, _COLOR_RUN,
    _COLOR_ERR, _COLOR_WAIT, form_label, page_head, section_title,
    set_combo_items,
)


def _short_ts(t: float) -> str:
    """紧凑时间：不足 1 小时用 mm:ss，否则 h:mm:ss。"""
    s = int(round(max(0.0, t)))
    h, m, sec = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def _dur_text(sec: float) -> str:
    """时长短语：12s / 1m05s / 1h02m。"""
    s = int(round(max(0.0, sec)))
    if s < 60:
        return f"{s}s"
    m, s2 = divmod(s, 60)
    if m < 60:
        return f"{m}m{s2:02d}s"
    h, m2 = divmod(m, 60)
    return f"{h}h{m2:02d}m"


def split_even(duration: float, step: float) -> list[list[float]]:
    """把整条视频按 step 秒等分，返回 [[起, 止], ...]（秒）。

    末段不足 step 也保留；但如果末段不足 1 秒，就并入前一段，
    避免出现四舍五入后起止相同、切割直接失败的碎片。
    """
    step = max(1.0, float(step))
    total = max(0.0, float(duration))
    if total <= 0:
        return []
    segs: list[list[float]] = []
    t = 0.0
    while total - t > step:
        segs.append([t, t + step])
        t += step
    segs.append([t, total])
    if len(segs) > 1 and segs[-1][1] - segs[-1][0] < 1.0:
        segs[-2][1] = total
        segs.pop()
    return segs


class TimelineRange(QWidget):
    """时间轴选区：拖两端手柄调边界、拖中段整体平移，支持多段。

    段以秒存放 [[start, end], ...]；吸附到 0.1 秒，`←/→` 可平移当前段。
    """

    changed = Signal(int, float, float)   # (段索引, 开始秒, 结束秒)
    picked = Signal(int)                  # 当前段切换
    clicked = Signal(int)                 # 点击段（未拖动）→ 展开精确输入

    PAD = 16
    BAR_H = 12
    HANDLE_W = 8
    HANDLE_H = 34
    HIT = 11
    MIN_LEN = 1.0            # 输出精确到秒，短于 1 秒的段四舍五入后就是 0 秒，直接判无效
    MIN_HANDLE_GAP = 12      # 当前段两枚手柄的最小显示间距（秒数再短也要能看到两个柄）
    STEP = 0.1

    def __init__(self, duration: float, parent=None):
        super().__init__(parent)
        self._dur = max(1.0, float(duration or 0.0))
        self._segs: list[list[float]] = []
        self._cur = -1
        self._drag: tuple[str, int] | None = None
        self._drag_x0 = 0.0
        self._drag_seg0: tuple[float, float] = (0.0, 0.0)
        self._press_x: float | None = None
        self._press_idx = -1
        self.setMinimumHeight(62)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    # ---- 数据接口 ----
    def segments(self) -> list[list[float]]:
        return [list(s) for s in self._segs]

    def current(self) -> int:
        return self._cur

    def set_segments(self, segs: list[list[float]], cur: int = 0) -> None:
        self._segs = [self._norm(a, b) for a, b in segs]
        self._cur = cur if 0 <= cur < len(self._segs) else (0 if self._segs else -1)
        self.update()

    def _norm(self, a: float, b: float) -> list[float]:
        """夹到片长内，并把起止不足最短长度的段补足。

        精确输入允许把开始改成和结束同一个值，之前会留下 0 秒的段：
        两个手柄重叠成一枚、拖也拖不动，只能靠重开弹窗恢复。
        """
        s = max(0.0, min(self._dur, float(a)))
        e = max(0.0, min(self._dur, float(b)))
        if s > e:
            s, e = e, s
        if e - s < self.MIN_LEN:
            if s + self.MIN_LEN <= self._dur:
                e = s + self.MIN_LEN
            else:
                s = max(0.0, e - self.MIN_LEN)
        return [s, e]

    def set_current(self, idx: int) -> None:
        if 0 <= idx < len(self._segs) and idx != self._cur:
            self._cur = idx
            self.update()
            self.picked.emit(idx)

    def set_segment(self, idx: int, start: float, end: float) -> None:
        """外部精确输入回写：只更新数据，不再发 changed 防循环。"""
        if 0 <= idx < len(self._segs):
            self._segs[idx] = self._norm(start, end)
            self.update()

    def add_segment(self) -> int:
        """新增一段：优先接在最后一段之后；片尾没空间就放进最大空白处。

        旧逻辑在片尾剩余不足时会固定放在「片尾前 10 秒」，与已有段重叠，
        多段连续切割时每加一段都要手动拖开。
        """
        target = max(self.MIN_LEN, min(10.0, self._dur * 0.1))
        if not self._segs:
            nxt = [0.0, min(self._dur, target)]
        else:
            tail = max(e for _s, e in self._segs)
            if self._dur - tail >= self.MIN_LEN:
                nxt = [tail, min(self._dur, tail + target)]
            else:
                gaps: list[tuple[float, float, float]] = []
                prev = 0.0
                for s, e in sorted(self._segs):
                    if s - prev > self.MIN_LEN:
                        gaps.append((s - prev, prev, s))
                    prev = max(prev, e)
                if self._dur - prev > self.MIN_LEN:
                    gaps.append((self._dur - prev, prev, self._dur))
                if gaps:
                    _gap, gs, ge = max(gaps, key=lambda x: x[0])
                    nxt = [gs, min(ge, gs + target)]
                else:
                    nxt = [max(0.0, self._dur - target), self._dur]
        self._segs.append(nxt)
        self._cur = len(self._segs) - 1
        self.update()
        self.picked.emit(self._cur)
        return self._cur

    def remove_segment(self, idx: int) -> None:
        if 0 <= idx < len(self._segs):
            self._segs.pop(idx)
            self._cur = max(0, min(self._cur, len(self._segs) - 1))
            self.update()
            self.picked.emit(self._cur)

    def duration(self) -> float:
        return self._dur

    # ---- 坐标换算（始终映射整条视频）----
    def _x(self, t: float) -> float:
        w = max(self.width(), 1)
        return self.PAD + t / max(1e-6, self._dur) * (w - 2 * self.PAD)

    def _t(self, x: float) -> float:
        w = max(self.width(), 1)
        span = max(1.0, w - 2 * self.PAD)
        return max(0.0, min(self._dur, (x - self.PAD) / span * self._dur))

    def _snap(self, t: float) -> float:
        return round(t / self.STEP) * self.STEP

    # ---- 绘制 ----
    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = self.width()
        x0, x1 = self.PAD, max(self.PAD + 1, w - self.PAD)
        cy = 28.0
        bh = self.BAR_H

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#e8ecf6"))
        p.drawRoundedRect(QRectF(x0, cy - bh / 2, x1 - x0, bh), 6, 6)

        # 段可能落在可视范围外，统一裁剪到轨道区
        p.save()
        p.setClipRect(QRectF(x0, 0, x1 - x0, self.height()))
        for i, (s, e) in enumerate(self._segs):
            if i == self._cur:
                xs, xe = self._display_handles()
            else:
                xs, xe = self._x(s), self._x(e)
            body = QRectF(xs, cy - bh / 2, max(1.0, xe - xs), bh)
            if i == self._cur:
                fill = QColor("#4f5bd5")
                fill.setAlpha(64)
                p.setBrush(fill)
                p.setPen(QPen(QColor("#4f5bd5"), 1.5))
            else:
                p.setBrush(QColor("#c3cbf0"))
                p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(body, 5, 5)

        if 0 <= self._cur < len(self._segs):
            # 窄段也按最小间距把两枚手柄分开放，保证「两个柄确定范围」
            for xt in self._display_handles():
                p.setPen(QPen(QColor("#4f5bd5"), 1.4))
                p.setBrush(QColor("#ffffff"))
                p.drawRoundedRect(
                    QRectF(xt - self.HANDLE_W / 2, cy - self.HANDLE_H / 2,
                           self.HANDLE_W, self.HANDLE_H), 4, 4)
                p.setPen(QPen(QColor("#4f5bd5"), 2))
                p.drawLine(QPointF(xt, cy - 7), QPointF(xt, cy + 7))
        p.restore()

        f = QFont(self.font())
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(QColor("#9aa3bd"))
        half = (x1 - x0) / 2
        p.drawText(QRectF(x0, cy + 20, half, 16),
                   Qt.AlignmentFlag.AlignLeft, _short_ts(0.0))
        p.drawText(QRectF(x0 + half, cy + 20, half, 16),
                   Qt.AlignmentFlag.AlignRight, _short_ts(self._dur))

        if self._drag and 0 <= self._cur < len(self._segs):
            s, e = self._segs[self._cur]
            p.setPen(QColor("#4f5bd5"))
            p.drawText(QRectF(x0, 2, x1 - x0, 16),
                       Qt.AlignmentFlag.AlignRight,
                       f"{_short_ts(s)} – {_short_ts(e)}"
                       f"  ({_dur_text(e - s)})")

    # ---- 交互 ----
    def _display_handles(self) -> tuple[float, float]:
        """当前段两枚手柄的绘制 x。

        段太短时真实两端只差一两像素，两枚手柄会叠成一枚；这里以段中心为
        基准向两侧撑开到最小间距，界面上始终是「两个柄确定一个范围」。
        拖动按位移增量换算时间，撑开不会造成起点跳变。
        """
        s, e = self._segs[self._cur]
        xs, xe = self._x(s), self._x(e)
        gap = self.MIN_HANDLE_GAP
        if xe - xs >= gap:
            return (xs, xe)
        w = max(self.width(), 1)
        c = (xs + xe) / 2
        c = min(max(c, self.PAD + gap / 2), w - self.PAD - gap / 2)
        return (c - gap / 2, c + gap / 2)

    def _hit(self, pos) -> tuple[str | None, int]:
        if not self._segs:
            return (None, -1)
        x = pos.x()
        # 当前段优先：手柄可能是撑开画的，先按显示位置判定
        if 0 <= self._cur < len(self._segs):
            hx_l, hx_r = self._display_handles()
            dl, dr = abs(x - hx_l), abs(x - hx_r)
            if dl <= self.HIT or dr <= self.HIT:
                # 两枚手柄的命中区重叠（窄段）时按最近的柄分派，左右都能拉
                if dl <= self.HIT and dr <= self.HIT:
                    return ("r", self._cur) if dr < dl else ("l", self._cur)
                return ("l", self._cur) if dl <= self.HIT else ("r", self._cur)
            if hx_l < x < hx_r:
                return ("move", self._cur)
        # 其它段：落在色块内就只操作这一段（避免相邻短段的边界互相抢点击）
        for i, (s, e) in enumerate(self._segs):
            if i == self._cur:
                continue
            xs, xe = self._x(s), self._x(e)
            if xs < x < xe:
                if xe - xs <= self.HANDLE_W:
                    return ("move", i)
                if abs(x - xs) <= self.HIT:
                    return ("l", i)
                if abs(x - xe) <= self.HIT:
                    return ("r", i)
                return ("move", i)
        # 落在空白处：允许抓住任意段的边界手柄（窄段也能拖）
        order = [i for i in range(len(self._segs)) if i != self._cur]
        for i in order:
            s, e = self._segs[i]
            xs, xe = self._x(s), self._x(e)
            if xe - xs <= self.HANDLE_W and abs(x - (xs + xe) / 2) <= self.HIT:
                return ("move", i)
        for i in order:
            s, e = self._segs[i]
            if abs(x - self._x(s)) <= self.HIT:
                return ("l", i)
            if abs(x - self._x(e)) <= self.HIT:
                return ("r", i)
        return (None, -1)

    def mousePressEvent(self, ev) -> None:
        if ev.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(ev)
        kind, idx = self._hit(ev.position())
        if idx < 0:
            return
        if idx != self._cur:
            self._cur = idx
            self.picked.emit(idx)
        self._drag = (kind, idx)
        self._drag_x0 = self._t(ev.position().x())
        self._drag_seg0 = tuple(self._segs[idx])
        self._press_x = ev.position().x()
        self._press_idx = idx
        self.setCursor(Qt.CursorShape.ClosedHandCursor
                       if kind == "move" else Qt.CursorShape.SizeHorCursor)
        self.update()

    def mouseMoveEvent(self, ev) -> None:
        if not self._drag:
            kind, _idx = self._hit(ev.position())
            self.setCursor(
                Qt.CursorShape.SizeHorCursor if kind in ("l", "r")
                else Qt.CursorShape.OpenHandCursor if kind == "move"
                else Qt.CursorShape.ArrowCursor)
            return
        kind, idx = self._drag
        d = self._t(ev.position().x()) - self._drag_x0
        s0, e0 = self._drag_seg0
        # 按位移增量换算（而非指针绝对位置）：手柄可能被撑开绘制，增量不会跳变
        if kind == "l":
            self._segs[idx][0] = self._snap(
                min(max(0.0, s0 + d), e0 - self.MIN_LEN))
        elif kind == "r":
            self._segs[idx][1] = self._snap(
                max(min(self._dur, e0 + d), s0 + self.MIN_LEN))
        else:
            length = e0 - s0
            s = self._snap(min(max(0.0, s0 + d), self._dur - length))
            self._segs[idx] = [s, self._snap(s + length)]
        self.update()
        self.changed.emit(idx, *self._segs[idx])

    def mouseReleaseEvent(self, ev) -> None:
        if self._drag:
            moved = (self._press_x is not None
                     and abs(ev.position().x() - self._press_x) >= 3)
            self._drag = None
            kind, idx = self._hit(ev.position())
            self.setCursor(
                Qt.CursorShape.SizeHorCursor if kind in ("l", "r")
                else Qt.CursorShape.OpenHandCursor if kind == "move"
                else Qt.CursorShape.ArrowCursor)
            self.update()
            # 只是单击（没拖动）→ 通知外层展开精确输入
            if not moved and self._press_idx >= 0:
                self.clicked.emit(self._press_idx)
        self._press_x = None
        self._press_idx = -1
        super().mouseReleaseEvent(ev)

    def keyPressEvent(self, ev) -> None:
        if not (0 <= self._cur < len(self._segs)):
            return super().keyPressEvent(ev)
        step = self.STEP * (10 if ev.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1)
        s, e = self._segs[self._cur]
        if ev.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            d = -step if ev.key() == Qt.Key.Key_Left else step
            if ev.modifiers() & Qt.KeyboardModifier.ControlModifier:
                # Ctrl+方向：只动结束点
                ne = max(s + self.MIN_LEN, min(self._dur, e + d))
                self._segs[self._cur][1] = self._snap(ne)
            else:
                length = e - s
                ns = min(max(0.0, s + d), self._dur - length)
                self._segs[self._cur] = [self._snap(ns), self._snap(ns + length)]
            self.update()
            self.changed.emit(self._cur, *self._segs[self._cur])
            return
        super().keyPressEvent(ev)


class CutRow(QWidget):
    """切割文件行：文件名 + 时间段汇总 + 编辑时间段 + 进度。"""

    edit_requested = Signal(object)    # self
    remove_requested = Signal(object)  # self

    def __init__(self, name: str, size_text: str, parent=None):
        super().__init__(parent)
        self.setObjectName("TaskRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 7, 10, 7)
        lay.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.name_lbl = QLabel(name)
        self.name_lbl.setObjectName("TaskName")
        self.name_lbl.setToolTip(name)
        self.name_lbl.setMinimumWidth(150)
        top.addWidget(self.name_lbl, 1)
        self.size_lbl = QLabel(size_text)
        self.size_lbl.setObjectName("TaskMeta")
        top.addWidget(self.size_lbl, 0)
        self.edit_btn = QPushButton("时间段")
        self.edit_btn.setObjectName("Ghost")
        self.edit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.edit_btn.setToolTip("设置这段的切割时间段（开始 - 结束）")
        self.edit_btn.clicked.connect(lambda: self.edit_requested.emit(self))
        top.addWidget(self.edit_btn, 0)
        lay.addLayout(top)

        self.info_lbl = QLabel("未设置时间段")
        self.info_lbl.setObjectName("TaskMeta")
        self.info_lbl.setWordWrap(True)
        lay.addWidget(self.info_lbl)

        bot = QHBoxLayout()
        bot.setSpacing(10)
        self.bar = QProgressBar()
        self.bar.setObjectName("TaskBar")
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setFixedHeight(8)
        self.bar.setTextVisible(False)
        bot.addWidget(self.bar, 1)
        self.pct_lbl = QLabel("0%")
        self.pct_lbl.setObjectName("TaskPct")
        self.pct_lbl.setFixedWidth(40)
        bot.addWidget(self.pct_lbl, 0)
        close = QToolButton()
        close.setText("×")
        close.setObjectName("TaskRemove")
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.clicked.connect(lambda: self.remove_requested.emit(self))
        bot.addWidget(close, 0)
        lay.addLayout(bot)

    def set_segments_text(self, text: str) -> None:
        self.info_lbl.setText(text)

    def set_progress(self, pct: int) -> None:
        self.bar.setValue(min(max(pct, 0), 100))
        self.pct_lbl.setText(f"{pct}%")
        self.pct_lbl.setStyleSheet("")

    def set_running(self) -> None:
        self.pct_lbl.setStyleSheet(f"color:{_COLOR_RUN};font-weight:700;")

    def set_waiting(self) -> None:
        self.set_progress(0)
        self.pct_lbl.setText("等待中")
        self.pct_lbl.setStyleSheet(f"color:{_COLOR_WAIT};")

    def set_done(self, ok: bool, text: str) -> None:
        self.bar.setValue(100 if ok else 0)
        color = _COLOR_OK if ok else _COLOR_ERR
        self.pct_lbl.setText(text)
        self.pct_lbl.setStyleSheet(f"color:{color};font-weight:700;")

    def set_cancelled(self) -> None:
        self.bar.setValue(0)
        self.pct_lbl.setText("已取消")
        self.pct_lbl.setStyleSheet(f"color:{_COLOR_WAIT};font-weight:700;")


class CutDialog(QDialog):
    """时间段编辑对话框：拖动时间轴选起止，精确输入作为可选辅助。"""

    MAX_CHIPS = 8   # 超过这个段数就收起逐个标签，只显示汇总

    def __init__(self, parent, existing: list[list[str]], duration: float = 0.0):
        super().__init__(parent)
        self.setWindowTitle("设置切割时间段")
        self._dur = float(duration or 0.0)
        self._result: list[list[str]] = []
        self._chip_btns: list[QPushButton] = []
        self._chip_hint: QLabel | None = None
        self._build(existing)

    def _build(self, existing: list[list[str]]) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        head = QHBoxLayout()
        tip = QLabel("时间轴固定显示整条视频：拖两端手柄粗调，点击色块可精确输入。")
        tip.setStyleSheet("color:#8b93ab;font-size:12px;")
        head.addWidget(tip)
        head.addStretch(1)
        self._src_lbl = QLabel(
            f"源时长 {_short_ts(self._dur)}" if self._dur > 0
            else "源时长未知（按 1 分钟估算）")
        self._src_lbl.setStyleSheet("color:#5b6478;font-size:12px;")
        head.addWidget(self._src_lbl)
        lay.addLayout(head)

        self.timeline = TimelineRange(self._dur if self._dur > 0 else 60.0)
        self.timeline.changed.connect(self._on_timeline_changed)
        self.timeline.picked.connect(self._on_picked)
        self.timeline.clicked.connect(self._on_timeline_clicked)
        lay.addWidget(self.timeline)

        self._chip_box = QWidget()
        self._chip_lay = QHBoxLayout(self._chip_box)
        self._chip_lay.setContentsMargins(0, 0, 0, 0)
        self._chip_lay.setSpacing(6)
        lay.addWidget(self._chip_box)

        # 精确输入默认收起：需要秒级精度或批量粘贴时再展开
        self._fine = QWidget()
        fl = QHBoxLayout(self._fine)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(8)
        self._sf = TimeField()
        self._ef = TimeField()
        self._sf.setToolTip("开始时间（精确到秒）")
        self._ef.setToolTip("结束时间（精确到秒）")
        self._sf.valueChanged.connect(self._on_fine_changed)
        self._ef.valueChanged.connect(self._on_fine_changed)
        paste = QPushButton("粘贴时间")
        paste.setObjectName("Ghost")
        paste.setCursor(Qt.CursorShape.PointingHandCursor)
        paste.setToolTip("从剪贴板批量识别多段，如 00:00-00:10 / 01:30-02:00")
        paste.clicked.connect(self._paste_clipboard)
        fl.addWidget(QLabel("精确"))
        fl.addWidget(self._sf, 1)
        fl.addWidget(QLabel("—"))
        fl.addWidget(self._ef, 1)
        fl.addWidget(paste)
        self._fine.setVisible(False)
        lay.addWidget(self._fine)

        bar = QHBoxLayout()
        self._fine_btn = QPushButton("精确输入")
        self._fine_btn.setObjectName("Ghost")
        self._fine_btn.setCheckable(True)
        self._fine_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fine_btn.setToolTip("展开后可输入到秒，或从剪贴板批量粘贴")
        self._fine_btn.toggled.connect(self._on_fine_toggled)

        # 等分：按固定秒数把整条视频切成等长片段（15 秒一段 → N 段）
        self._split_lbl = QLabel("等分每段")
        self._split_lbl.setStyleSheet("color:#5b6478;font-size:12px;")
        self._step = QSpinBox()
        self._step.setRange(1, 36000)
        self._step.setSuffix(" 秒")
        self._step.setFixedWidth(90)
        self._step.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._step.setToolTip("按这个秒数把整条视频等分，例如 15 秒")
        self._step.setValue(int(AppConfig.instance().get_cut("split_secs") or 15))
        self._step.valueChanged.connect(self._on_step_changed)
        self._split_btn = QPushButton("全片等分")
        self._split_btn.setObjectName("Ghost")
        self._split_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._split_btn.setToolTip("清空当前段，改成从 0 到片尾、每段固定秒数")
        self._split_btn.clicked.connect(self._split_even)
        self._split_hint = QLabel("")
        self._split_hint.setStyleSheet("color:#8b93ab;font-size:12px;")

        self._tot_lbl = QLabel("")
        self._tot_lbl.setStyleSheet("color:#8b93ab;font-size:12px;")
        ok = QPushButton("确定")
        ok.setObjectName("Primary")
        ok.clicked.connect(self._accept)
        cancel = QPushButton("取消")
        cancel.setObjectName("Ghost")
        cancel.clicked.connect(self.reject)
        bar.addWidget(self._fine_btn)
        bar.addSpacing(6)
        bar.addWidget(self._split_lbl)
        bar.addWidget(self._step)
        bar.addWidget(self._split_btn)
        bar.addWidget(self._split_hint)
        bar.addStretch(1)
        bar.addWidget(self._tot_lbl)
        bar.addWidget(cancel)
        bar.addWidget(ok)
        lay.addLayout(bar)

        # 初始段：沿用已设置的，否则给一段 0~10s（拖动即可改）
        segs: list[list[float]] = []
        for x in (existing or []):
            a = parse_ts(x[0]) or 0
            b = parse_ts(x[1]) or 0
            if b > a:
                segs.append([float(a), float(b)])
        if not segs:
            segs = [[0.0, min(self.timeline.duration(), 10.0)]]
        self.timeline.set_segments(segs, 0)
        self._rebuild_chips()
        self._sync_fine()
        self._refresh_totals()
        self._update_size()
        self._on_step_changed()

    def _update_size(self) -> None:
        self.resize(820, 330)

    # ---- 段标签 ----
    def _clear_chips(self) -> None:
        while self._chip_lay.count():
            it = self._chip_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._chip_btns.clear()

    @staticmethod
    def _chip_text(i: int, s: float, e: float) -> str:
        return f"#{i + 1}  {_short_ts(s)}–{_short_ts(e)} · {_dur_text(e - s)}"

    def _rebuild_chips(self) -> None:
        self._clear_chips()
        self._chip_hint = None
        segs = self.timeline.segments()
        cur = self.timeline.current()
        if len(segs) > self.MAX_CHIPS:
            # 等分成几十上百段时逐个标签会撑爆弹窗，改成一句汇总
            self._chip_hint = QLabel(self._chip_summary())
            self._chip_hint.setStyleSheet("color:#5b6478;font-size:12px;")
            self._chip_lay.addWidget(self._chip_hint)
        else:
            for i, (s, e) in enumerate(segs):
                btn = QPushButton(self._chip_text(i, s, e))
                btn.setObjectName("SegChip")
                btn.setCheckable(True)
                btn.setChecked(i == cur)
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.clicked.connect(lambda _=False, k=i: self._pick(k))
                x = QToolButton()
                x.setText("×")
                x.setObjectName("ChipClose")
                x.setCursor(Qt.CursorShape.PointingHandCursor)
                x.setToolTip("删除此段")
                x.clicked.connect(lambda _=False, k=i: self._remove_seg(k))
                self._chip_lay.addWidget(btn)
                self._chip_lay.addWidget(x)
                self._chip_btns.append(btn)
        add = QPushButton("+ 添加")
        add.setObjectName("Ghost")
        add.setCursor(Qt.CursorShape.PointingHandCursor)
        add.setToolTip("追加一段，再拖动调整位置")
        add.clicked.connect(self._add_seg)
        self._chip_lay.addWidget(add)
        self._chip_lay.addStretch(1)

    def _chip_summary(self) -> str:
        segs = self.timeline.segments()
        if not segs:
            return ""
        first = segs[0][1] - segs[0][0]
        return (f"共 {len(segs)} 段 · 每段 {_dur_text(first)}"
                "（逐段标签已收起，点色块可微调）")

    def _pick(self, idx: int) -> None:
        self.timeline.set_current(idx)
        for i, b in enumerate(self._chip_btns):
            b.setChecked(i == self.timeline.current())
        # 点段标签 → 直接展开秒级输入，光看标签改不了时间
        self._show_fine()

    def _on_timeline_clicked(self, idx: int) -> None:
        """时间轴上单击色块（未拖动）：选中该段并展开精确输入。"""
        self._pick(idx)

    def _on_fine_toggled(self, on: bool) -> None:
        self._fine.setVisible(on)
        # 精确输入行占一行高度，展开/收起时同步窗口高度
        self.resize(self.width(), 372 if on else 330)

    def _show_fine(self) -> None:
        """展开精确输入，同步当前段数值并选中开始时间，方便直接键入。"""
        if not self._fine_btn.isChecked():
            self._fine_btn.setChecked(True)   # 触发 _on_fine_toggled
        self._sync_fine()
        self._sf.focus_secs()

    def _add_seg(self) -> None:
        self.timeline.add_segment()
        self._rebuild_chips()
        self._sync_fine()
        self._refresh_totals()

    # ---- 等分 ----
    def _on_step_changed(self, *_args) -> None:
        if self._dur <= 0:
            self._split_btn.setEnabled(False)
            self._split_hint.setText("源时长未知")
            return
        self._split_btn.setEnabled(True)
        n = len(split_even(self._dur, self._step.value()))
        self._split_hint.setText(f"→ {n} 段")

    def _split_even(self) -> None:
        """按固定秒数把整条视频等分：0 ~ 片尾，每段 step 秒。"""
        if self._dur <= 0:
            QMessageBox.information(
                self, "源时长未知",
                "没有探测到视频时长，无法等分；请用拖动或精确输入设置。")
            return
        step = self._step.value()
        segs = split_even(self._dur, step)
        if not segs:
            return
        if len(segs) > 60:
            yes = QMessageBox.question(
                self, "等分切割",
                f"整条视频将切成 {len(segs)} 段（每段 {step} 秒），"
                f"输出 {len(segs)} 个文件。继续吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if yes != QMessageBox.StandardButton.Yes:
                return
        AppConfig.instance().update_section("cut", {"split_secs": step})
        self.timeline.set_segments(segs, 0)
        self._rebuild_chips()
        self._sync_fine()
        self._refresh_totals()

    def _remove_seg(self, idx: int) -> None:
        if len(self.timeline.segments()) <= 1:
            QMessageBox.information(self, "提示", "至少保留一段。")
            return
        self.timeline.remove_segment(idx)
        self._rebuild_chips()
        self._sync_fine()
        self._refresh_totals()

    # ---- 联动 ----
    def _on_timeline_changed(self, idx: int, s: float, e: float) -> None:
        if 0 <= idx < len(self._chip_btns):
            self._chip_btns[idx].setText(self._chip_text(idx, s, e))
        if self._chip_hint is not None:
            self._chip_hint.setText(self._chip_summary())
        self._sync_fine()
        self._refresh_totals()

    def _on_picked(self, idx: int) -> None:
        for i, b in enumerate(self._chip_btns):
            b.setChecked(i == idx)
        self._sync_fine()

    def _sync_fine(self) -> None:
        i = self.timeline.current()
        segs = self.timeline.segments()
        if not (0 <= i < len(segs)):
            return
        s, e = segs[i]
        self._sf.blockSignals(True)
        self._ef.blockSignals(True)
        self._sf.set_secs(int(round(s)))
        self._ef.set_secs(int(round(e)))
        self._sf.blockSignals(False)
        self._ef.blockSignals(False)

    def _on_fine_changed(self) -> None:
        i = self.timeline.current()
        self.timeline.set_segment(i, self._sf.secs(), self._ef.secs())
        segs = self.timeline.segments()
        if 0 <= i < len(segs) and i < len(self._chip_btns):
            self._chip_btns[i].setText(self._chip_text(i, *segs[i]))
        if self._chip_hint is not None:
            self._chip_hint.setText(self._chip_summary())
        self._sync_fine()   # 回填「最短 1 秒」自动修正后的值
        self._refresh_totals()


    def _refresh_totals(self) -> None:
        segs = self.timeline.segments()
        total = sum(max(0.0, e - s) for s, e in segs)
        self._set_tot(f"{len(segs)} 段 · 总时长 {_dur_text(total)}", ok=True)

    def _set_tot(self, text: str, ok: bool) -> None:
        self._tot_lbl.setText(text)
        if not text:
            self._tot_lbl.setStyleSheet("color:#8b93ab;font-size:12px;")
            return
        color, bg = (("#2f9e54", "#e7f6ec") if ok else ("#d1495b", "#fdecee"))
        self._tot_lbl.setStyleSheet(
            f"color:{color};background:{bg};border-radius:999px;"
            "padding:3px 12px;font-size:12px;font-weight:600;")

    # ---- 粘贴 ----
    def _parse_paste(self, text: str) -> list[tuple[int, int]]:
        pairs: list[tuple[int, int]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            a = b = None
            parts = [x.strip() for x in re.split(r"[-–—～~]", line)]
            if len(parts) == 2:
                a, b = parse_ts(parts[0]), parse_ts(parts[1])
            else:
                cells = [x for x in re.split(r"[\s,，]+", line) if x]
                if len(cells) == 2:
                    a, b = parse_ts(cells[0]), parse_ts(cells[1])
            if a is not None and b is not None and b > a:
                pairs.append((a, b))
        return pairs

    def _paste_clipboard(self) -> None:
        text = (QApplication.clipboard().text() or "").strip()
        if not text:
            return
        segs = self._parse_paste(text)
        if not segs:
            QMessageBox.information(self, "无法识别",
                                    f"未能从剪贴板解析出时间区间：\n{text}")
            return
        self.timeline.set_segments([[float(a), float(b)] for a, b in segs], 0)
        self._rebuild_chips()
        self._sync_fine()
        self._refresh_totals()

    def _accept(self) -> None:
        segs = self.timeline.segments()
        if not segs:
            QMessageBox.warning(self, "缺少时间段", "请至少设置一段。")
            return
        out: list[list[str]] = []
        for s, e in segs:
            ss, es = int(round(s)), int(round(e))
            if es <= ss:
                QMessageBox.warning(
                    self, "时间段无效",
                    f"「{fmt_secs(ss)} - {fmt_secs(es)}」结束必须晚于开始。")
                return
            out.append([fmt_secs(ss), fmt_secs(es)])
        self._result = out
        self.accept()

    def result_segments(self) -> list[list[str]]:
        return getattr(self, "_result", [])


class CutPage(QWidget):
    task_count_changed = Signal(int, int, int)  # running, done, failed
    duration_ready = Signal(str, float)         # (文件, 秒)

    def __init__(self, pool: TaskPool, parent=None):
        super().__init__(parent)
        self._pool = pool
        self._tasks: dict[str, CutTask] = {}
        self._rows: dict[str, CutRow] = {}
        self._segments: dict[str, list[list[str]]] = {}
        self._durations: dict[str, float] = {}   # 文件时长缓存（秒）
        self._done = self._failed = self._cancelled = 0
        self._env = None
        self.duration_ready.connect(self._on_duration_ready)
        self._build_ui()

    def _on_duration_ready(self, key: str, secs: float) -> None:
        if secs > 0:
            self._durations[key] = secs

    def _probe_duration(self, key: str) -> None:
        """后台探测时长，不阻塞添加文件。"""
        def work() -> None:
            try:
                ms = appenv.probe_duration_ms(Path(key))
            except Exception:
                ms = 0
            self.duration_ready.emit(key, (ms or 0) / 1000.0)
        threading.Thread(target=work, daemon=True).start()
        state.state.env_changed.connect(self._on_env_change)
        if state.state.env is not None:
            self._on_env_change()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 12)
        outer.setSpacing(12)

        # 整页滚动主体：参数全展开时页面变长滚动，不挤压任务列表
        self.scroll = QScrollArea()
        self.scroll.setObjectName("PageScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        blay = QVBoxLayout(body)
        blay.setContentsMargins(0, 0, 0, 0)
        blay.setSpacing(12)

        head = QHBoxLayout()
        head.addLayout(page_head("视频切割", "按时间段切割，快速流复制 / 精确重编码"))
        head.addStretch(1)
        blay.addLayout(head)

        self.dropbox = DropBox("把多个视频拖到这里，或点击添加",
                               "支持批量 · 可按秒等分全片，也可逐个设置时间段")
        self.dropbox.clicked.connect(self._pick_files)
        self.dropbox.files_dropped.connect(self.add_files)
        blay.addWidget(self.dropbox)
        self.setAcceptDrops(True)

        blay.addLayout(section_title("任务列表"))

        self.listarea = QScrollArea()
        self.listarea.setWidgetResizable(True)
        self.listarea.setObjectName("TaskList")
        self.listarea.setMinimumHeight(176)
        self.listcontainer = QWidget()
        self.listlay = QVBoxLayout(self.listcontainer)
        self.listlay.setContentsMargins(0, 0, 0, 0)
        self.listlay.setSpacing(4)
        self.listlay.addStretch(1)
        self.empty_hint = QLabel("暂无文件 — 拖拽视频到上方虚线框，或点击上方虚线框添加")
        self.empty_hint.setObjectName("EmptyHint")
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.listlay.addWidget(self.empty_hint)
        self.listlay.addStretch(1)
        self.listarea.setWidget(self.listcontainer)
        blay.addWidget(self.listarea)

        rt = section_title("切割参数")
        blay.addLayout(rt)

        card = QFrame()
        card.setObjectName("SettingCard")
        cardv = QVBoxLayout(card)
        cardv.setContentsMargins(16, 14, 16, 14)
        cardv.setSpacing(12)
        cols = QHBoxLayout()
        cols.setContentsMargins(0, 0, 0, 0)
        cols.setSpacing(22)

        def _col_form() -> QFormLayout:
            """两列参数区共用的紧凑表单：标签右对齐，左右两列可目视对齐。"""
            f = QFormLayout()
            f.setContentsMargins(0, 0, 0, 0)
            f.setHorizontalSpacing(10)
            f.setVerticalSpacing(10)
            f.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return f

        left = QVBoxLayout()
        left.setSpacing(10)
        right = QVBoxLayout()
        right.setSpacing(10)
        form = _col_form()
        rform = _col_form()

        f_mode = QHBoxLayout()
        f_mode.setSpacing(6)
        self.mode = QComboBox()
        set_combo_items(self.mode, [
            ("快速流复制", "copy", "不重编码，体积更小"),
            ("精确重编码", "reencode", "逐帧精确，体积可能增大"),
        ])
        self.mode.setCurrentIndex(1)  # 与标签「默认」一致
        self.mode.currentIndexChanged.connect(self._on_mode_changed)
        f_mode.addWidget(self.mode)
        f_mode.addWidget(HelpLabel("流复制不重新编码，速度最快但不保证首尾帧精确。"))
        f_mode.addStretch(1)
        form.addRow(form_label("切割方式"), f_mode)

        # 方式说明：重编码会用画质档位重新压缩，原片码率低时输出反而更大
        self.mode_hint = QLabel("")
        self.mode_hint.setWordWrap(True)
        self.mode_hint.setStyleSheet("color:#8b93ab;font-size:12px;")
        form.addRow(self.mode_hint)

        # 四档位：与压缩页同一体系（从慢到快），切档时 CRF 联动到该档默认值
        self.speed = Segmented([
            ("极致画质", "best"),
            ("高画质", "high"),
            ("均衡", "standard"),
            ("快速", "fast"),
        ])
        self.speed.currentChanged.connect(self._on_speed_changed)
        f_speed = QHBoxLayout()
        f_speed.setSpacing(6)
        f_speed.addWidget(self.speed)
        f_speed.addStretch(1)
        form.addRow(form_label("重编码速度"), f_speed)

        # CRF 滑杆（与压缩页控件形态一致；保留 self.crf 名称，取值接口不变）
        self.crf_zone = QWidget()
        cz = QHBoxLayout(self.crf_zone)
        cz.setContentsMargins(0, 0, 0, 0)
        cz.setSpacing(10)
        self.crf = QSlider(Qt.Orientation.Horizontal)
        self.crf.setObjectName("ParamSlider")
        self.crf.setRange(0, 51)
        self.crf.setValue(20)
        self.crf.valueChanged.connect(self._on_crf_changed)
        cz.addWidget(self.crf, 1)
        self.crf_val = QLabel("20")
        self.crf_val.setObjectName("RangeVal")
        cz.addWidget(self.crf_val)
        rform.addRow(form_label("CRF 画质"), self.crf_zone)

        self.crf_tag = QLabel(_crf_tag(20))
        self.crf_tag.setStyleSheet("color:#8b93ab;font-size:11px;")
        tag_row = QHBoxLayout()
        tag_row.setSpacing(6)
        tag_row.addWidget(self.crf_tag)
        tag_row.addWidget(HelpLabel("数值越低越清晰、文件越大；仅重编码时生效。"))
        tag_row.addStretch(1)
        right.addLayout(rform)
        right.addLayout(tag_row)
        right.addStretch(1)

        left.addLayout(form)
        left.addStretch(1)
        cols.addLayout(left, 1)
        cols.addLayout(right, 1)
        cardv.addLayout(cols)

        self.od = OutputDirRow()
        od_row = QHBoxLayout()
        od_row.setSpacing(10)
        od_row.addWidget(form_label("输出目录"))
        od_row.addWidget(self.od, 1)
        cardv.addLayout(od_row)
        blay.addWidget(card)

        # 先按档位联动，再用配置里的 CRF 覆盖，避免持久化的自定义值被默认值冲掉
        self.speed.setCurrentData("high")
        self.crf.setValue(int(AppConfig.instance().get_cut("crf") or 20))
        self._on_mode_changed()  # 初始同步 speed/crf 可用态（须在全部参数控件创建后）

        self.scroll.setWidget(body)
        self.scroll.viewport().installEventFilter(self)
        outer.addWidget(self.scroll, 1)

        # 底部操作（设计稿 .footer-actions：左提示/统计 + 右按钮组）
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.summary = QLabel("待添加文件")
        self.summary.setObjectName("Summary")
        actions.addWidget(self.summary)
        actions.addStretch(1)
        self.stop_btn = QPushButton("停止本轮")
        self.stop_btn.setObjectName("Ghost")
        self.stop_btn.clicked.connect(self._stop_all)
        self.split_btn = QPushButton("等分切割")
        self.split_btn.setObjectName("Ghost")
        self.split_btn.setToolTip("列表内每个文件按固定秒数等分整片，例如 15 秒一段")
        self.split_btn.clicked.connect(self._batch_split)
        self.add_btn = QPushButton("追加文件")
        self.add_btn.setObjectName("Ghost")
        self.add_btn.clicked.connect(self._pick_files)
        self.start_btn = QPushButton("开始切割")
        self.start_btn.setObjectName("Primary")
        self.start_btn.clicked.connect(self._start)
        actions.addWidget(self.stop_btn)
        actions.addWidget(self.split_btn)
        actions.addWidget(self.add_btn)
        actions.addWidget(self.start_btn)
        outer.addLayout(actions)

    # ---------------- 拖拽（页面滚动后，拖拽事件由 viewport 接收） ----------------
    def eventFilter(self, obj, ev) -> bool:
        if ev.type() == QEvent.Type.DragEnter and ev.mimeData().hasUrls():
            ev.acceptProposedAction()
            return True
        if ev.type() == QEvent.Type.Drop:
            paths = [u.toLocalFile() for u in ev.mimeData().urls()]
            ev.acceptProposedAction()
            self.add_files(paths)
            return True
        return super().eventFilter(obj, ev)

    # ---- env / 参数联动 ----
    def _on_env_change(self) -> None:
        self._env = state.state.env

    def _on_mode_changed(self) -> None:
        reenc = self.mode.currentData() == "reencode"
        self.speed.setEnabled(reenc)
        self.crf_zone.setEnabled(reenc)
        if reenc:
            self.mode_hint.setText(
                f"重编码会用当前画质档位（CRF {self.crf.value()}）重新压缩："
                "切点逐帧精确，但如果原片码率较低，输出可能比原片更大。"
                "目的只是减小体积时请选「快速流复制」，或用「视频压缩」页。")
            self.mode_hint.setStyleSheet("color:#b7791f;font-size:12px;")
        else:
            self.mode_hint.setText(
                "流复制不重新编码，体积按时长比例缩小、速度最快且无损；"
                "切点对齐最近关键帧，首尾可能有约 1 秒偏差。")
            self.mode_hint.setStyleSheet("color:#8b93ab;font-size:12px;")

    def _on_speed_changed(self, *_args) -> None:
        # 档位=预设包：未手动调整前，CRF 跟随档位默认值
        self.crf.setValue(CRF_BY_SPEED.get(self.speed.currentData(), 20))

    def _on_crf_changed(self, v: int) -> None:
        self.crf_val.setText(str(v))
        self.crf_tag.setText(_crf_tag(v))
        if self.mode.currentData() == "reencode":
            self.mode_hint.setText(
                f"重编码会用当前画质档位（CRF {v}）重新压缩："
                "切点逐帧精确，但如果原片码率较低，输出可能比原片更大。"
                "目的只是减小体积时请选「快速流复制」，或用「视频压缩」页。")

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择视频文件", "",
            "视频文件 (*.mp4 *.mkv *.mov *.webm *.avi *.ts *.m4v *.flv);;所有文件 (*)")
        self.add_files(files)

    # ---- 文件列表 / 拖拽 ----
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        event.acceptProposedAction()
        self.add_files(paths)

    def add_files(self, paths: list[str]) -> None:
        for raw in paths:
            p = Path(raw)
            if not p.exists() or not p.is_file():
                continue
            if p.suffix.lower() not in VIDEO_EXTS:
                QMessageBox.information(self, "已跳过", f"非视频文件已跳过：{p.name}")
                continue
            key = str(p)
            if key in self._tasks:
                continue
            row = CutRow(p.name, human_size(p.stat().st_size))
            row.edit_requested.connect(lambda r, s=key: self._edit_segments(s))
            row.remove_requested.connect(lambda r, s=key: self._remove_row(s))
            self.listlay.insertWidget(self.listlay.count() - 1, row)
            self._rows[key] = row
            self._tasks[key] = None
            self._segments[key] = []
            self._probe_duration(key)   # 时间轴需要总时长
            self._refresh_summary()

    def _remove_row(self, key: str) -> None:
        task = self._tasks.get(key)
        if task is not None and task.status == RUNNING:
            task.request_stop()
        self._tasks.pop(key, None)
        self._segments.pop(key, None)
        self._durations.pop(key, None)
        row = self._rows.pop(key, None)
        if row:
            row.setParent(None)
            row.deleteLater()
        self._refresh_summary()

    def _edit_segments(self, key: str) -> None:
        task = self._tasks.get(key)
        if task is not None and task.status == RUNNING:
            QMessageBox.information(self, "提示", "正在切割中，请先停止。")
            return
        dur = self._durations.get(key) or 0.0
        if dur <= 0:
            # 异步探测可能还没回来：这里同步兜底一次（ffprobe 通常几百毫秒）
            try:
                ms = appenv.probe_duration_ms(Path(key))
                dur = (ms or 0) / 1000.0
                if dur > 0:
                    self._durations[key] = dur
            except Exception:
                dur = 0.0
        dlg = CutDialog(self, self._segments.get(key, []), duration=dur)
        if dlg.exec():
            segs = dlg.result_segments()
            self._segments[key] = segs
            row = self._rows.get(key)
            if row:
                row.set_segments_text(self._segments_text(segs))
            self._refresh_summary()

    @staticmethod
    def _segments_text(segs: list[list[str]]) -> str:
        """任务行时间段摘要：段数多时只给首尾，避免整行被撑高。"""
        if not segs:
            return ""
        if len(segs) > 6:
            return f"{len(segs)} 段（等分）· {segs[0][0]}–{segs[-1][1]}"
        return f"{len(segs)} 段 · " + " / ".join(f"{s}~{e}" for s, e in segs)

    def _batch_split(self) -> None:
        """批量等分：列表内每个文件按同一秒数把整片切开。"""
        if not self._tasks:
            QMessageBox.information(self, "提示", "请先添加要切割的视频。")
            return
        if any(t is not None and t.status == RUNNING for t in self._tasks.values()):
            QMessageBox.information(self, "提示", "正在切割中，请先停止。")
            return
        cfg = AppConfig.instance()
        default = int(cfg.get_cut("split_secs") or 15)
        secs, ok = QInputDialog.getInt(
            self, "等分切割", "每隔几秒切一段（对列表内全部文件生效）：",
            default, 1, 36000, 1)
        if not ok:
            return
        cfg.update_section("cut", {"split_secs": secs})
        done, skipped = 0, []
        for key in list(self._tasks):
            dur = self._durations.get(key) or 0.0
            if dur <= 0:
                try:
                    dur = (appenv.probe_duration_ms(Path(key)) or 0) / 1000.0
                except Exception:
                    dur = 0.0
                if dur > 0:
                    self._durations[key] = dur
            if dur <= 0:
                skipped.append(Path(key).name)
                continue
            segs = [[fmt_secs(int(round(s))), fmt_secs(int(round(e)))]
                    for s, e in split_even(dur, secs)]
            self._segments[key] = segs
            row = self._rows.get(key)
            if row is not None:
                row.set_segments_text(self._segments_text(segs))
            done += 1
        msg = f"已按每段 {secs} 秒为 {done} 个文件设置时间段，点「开始切割」执行。"
        if skipped:
            msg += "\n\n未能读取时长，已跳过：\n" + "\n".join(skipped[:5])
            if len(skipped) > 5:
                msg += f"\n…… 共 {len(skipped)} 个"
        QMessageBox.information(self, "等分切割", msg)

    # ---- 运行 ----
    def _start(self) -> None:
        pending = [k for k, t in self._tasks.items() if t is None]
        without = [k for k in pending if not self._segments.get(k)]
        if not pending:
            QMessageBox.information(self, "提示", "请先添加要切割的视频。")
            return
        to_run = [k for k in pending if k not in without]
        if not to_run:
            QMessageBox.warning(self, "缺少时间段",
                                "请先为视频「设置时间段」（至少一个 开始-结束）。")
            return

        cfg = AppConfig.instance()
        mode = self.mode.currentData()
        enc = self._env.encoder if self._env else "libx264"
        params = {
            "mode": mode,
            "encoder": enc,
            "crf": self.crf.value(),
            "preset": PRESET_BY_SPEED[self.speed.currentData()],
        }
        cfg.update_section("cut", {   # 批量一次落盘
            "mode": mode,
            "crf": self.crf.value(),
            "preset": params["preset"],
        })
        top_vals = {"output_dir_mode": self.od.mode_data()}
        if self.od.mode_data() == "custom":
            top_vals["output_dir_custom"] = self.od.custom_text()
        cfg.update(top_vals)

        for k in to_run:
            task = CutTask(k, [list(s) for s in self._segments[k]], dict(params))
            self._tasks[k] = task
            task.signals.progress.connect(lambda pct, sk=k: self._on_progress(sk, pct))
            task.signals.finished.connect(self._on_finished)
            self._rows[k].set_waiting()
            self._pool.add(task)
        self._refresh_summary()

    def _stop_all(self) -> None:
        for t in self._tasks.values():
            if t is not None and t.status == RUNNING:
                t.request_stop()

    # ---- 事件 ----
    def _on_progress(self, key: str, pct: int) -> None:
        row = self._rows.get(key)
        if row is not None:
            row.set_running()
            row.set_progress(pct)

    def _on_finished(self, task: CutTask) -> None:
        row = self._rows.get(task.input_path)
        if row is None:
            return
        if task.status == SUCCESS:
            row.set_done(True, "完成")
            out_total = 0
            for p in task.outputs:
                try:
                    out_total += Path(p).stat().st_size
                except OSError:
                    pass
            try:
                src = Path(task.input_path).stat().st_size
            except OSError:
                src = 0
            text = f"已输出 {len(task.outputs)} 个文件 · {human_size(out_total)}"
            if src > 0 and out_total > 0:
                ratio = out_total / src
                if ratio > 1.02:
                    text += (f"（原片 {human_size(src)}，增大 {int(round((ratio - 1) * 100))}%"
                            "｜重编码码率高于原片，改用「快速流复制」可减小体积）")
                else:
                    text += f"（为原片 {int(round(ratio * 100))}%）"
            row.set_segments_text(text)
            self._done += 1
        elif task.status == CANCELLED:
            row.set_cancelled()
            self._cancelled += 1
        else:
            row.set_done(False, "失败")
            row.setToolTip(task.message)
            self._failed += 1
        self._refresh_summary()

    def _refresh_summary(self) -> None:
        self.summary.setText(
            f"共 {len(self._tasks)} 个 ｜ 完成 {self._done} ｜ 失败 {self._failed} ｜ 取消 {self._cancelled}")
        self.empty_hint.setVisible(len(self._tasks) == 0)
        running = sum(1 for t in self._tasks.values() if t and t.status == RUNNING)
        self.task_count_changed.emit(running, self._done, self._failed)

    def snapshot_counts(self) -> tuple[int, int, int]:
        running = sum(1 for t in self._tasks.values() if t and t.status == RUNNING)
        return running, self._done, self._failed