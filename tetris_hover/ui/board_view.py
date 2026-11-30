"""Widget that paints the board, pieces, ghost, preview, score overlay, and
the effect layer (flashes, beams, callouts, shake)."""
import math
import random
import time
from typing import List, Optional, Tuple

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QWidget

from ..core.game import Game, Piece
from ..core.pieces import BOARD_H, BOARD_W, BUFFER, SHAPES, TOTAL_H
from .effects import EffectLayer
from .themes import Theme


HOLD_W_CELLS = 5
PREVIEW_W_CELLS = 5
PREVIEW_COUNT = 4
SCORE_BUMP_MS = 350
SCORE_BUMP_MAX = 1.35

# Shimmer: a diagonal glint crosses the blocks once per period.
SHIMMER_PERIOD_MS = 5200
SHIMMER_SWEEP_MS = 900
# Multiplier at which speed lines start, and where they reach full density.
SPEED_LINES_FROM = 2.5
SPEED_LINES_FULL = 7.0
# Ember blocks breathe through this many cached brightness steps.
EMBER_PULSE_STEPS = 8

# Display faces. Bahnschrift ships with Windows 10+ and has the condensed,
# engineered look banners want; the rest are fallbacks.
_BANNER_FAMILIES = ["Bahnschrift", "Segoe UI", "DejaVu Sans", "Arial"]


def clear_banner(lines: int, t_spin: str, combo: int, b2b: int,
                 perfect: bool) -> Tuple[List[Tuple[str, float]], bool]:
    """Banner text for a lock result. Returns ([(text, relative size)], big)
    — empty when the lock isn't worth announcing (a plain single). `combo`
    and `b2b` are the session counters *after* the clear was applied."""
    out: List[Tuple[str, float]] = []
    big = False
    if t_spin == 'full':
        out.append((("T-SPIN", "T-SPIN SINGLE", "T-SPIN DOUBLE", "T-SPIN TRIPLE")[min(lines, 3)], 1.0))
        big = lines >= 2
    elif t_spin == 'mini' and lines:
        # A mini with no lines is too slight to announce; it still scores.
        out.append(("MINI T-SPIN", 0.8))
    elif lines == 4:
        out.append(("QUAD", 1.35))
        big = True
    elif lines == 3:
        out.append(("TRIPLE", 1.0))
    elif lines == 2:
        out.append(("DOUBLE", 0.9))
    if perfect and lines > 0:
        out.insert(0, ("ALL CLEAR", 1.2))
        big = True
    hard = lines == 4 or (bool(t_spin) and lines >= 1)
    if hard and b2b >= 2:
        out.append((f"BACK-TO-BACK ×{b2b - 1}", 0.6))
    if lines > 0 and combo >= 2:
        out.append((f"{combo} COMBO", 0.7))
    return out, big

# 8-direction offsets for drawing a text outline. A plain drop shadow only
# helps against dark backgrounds — the overlay can sit over a white browser
# or bright wallpaper, so we stroke in every direction.
_OUTLINE_OFFSETS = ((-1, -1), (-1, 0), (-1, 1),
                    (0, -1),           (0, 1),
                    (1, -1),  (1, 0),  (1, 1))

def _draw_outlined_text(p: QPainter, x: int, y: int, text: str,
                        fill: QColor,
                        outline_rgb: tuple = (0, 0, 0),
                        outline_alpha: int = 210) -> None:
    outline = QColor(outline_rgb[0], outline_rgb[1], outline_rgb[2], outline_alpha)
    p.setPen(outline)
    for dx, dy in _OUTLINE_OFFSETS:
        p.drawText(x + dx, y + dy, text)
    p.setPen(fill)
    p.drawText(x, y, text)


def _draw_neon_text(p: QPainter, x: int, y: int, text: str,
                    glow_rgb: tuple, core_alpha: int = 250,
                    light: bool = False) -> None:
    """Lit-sign text on a transparent canvas: crisp glyphs with a tight,
    smooth halo.

    The glyphs are turned into an outline path and the halo is that path
    stroked with wide, faint, round-joined pens — a real even falloff around
    every stroke. (Stamping offset copies of the text, the obvious trick,
    smears: the copies read as ghost letters, worst on thin digits and on
    the small multiplier readout.) Layers, back to front:
      1. dark keyline — keeps the text legible on white wallpapers and gives
         the colour something darker to sit on;
      2. one or two colour halo strokes, sized from the font height so small
         text gets a proportionally small glow;
      3. the solid glyphs in a lightened tint of the glow colour.
    `light` drops the outer halo — used for banners, which are redrawn at a
    new size every frame.
    """
    font = p.font()
    fh = p.fontMetrics().height()
    path = QPainterPath()
    path.addText(float(x), float(y), font, text)

    p.save()
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setBrush(Qt.NoBrush)

    def stroke(width: float, color: QColor) -> None:
        pen = QPen(color)
        pen.setWidthF(width)
        pen.setJoinStyle(Qt.RoundJoin)
        pen.setCapStyle(Qt.RoundCap)
        p.setPen(pen)
        p.drawPath(path)

    r, g, b = glow_rgb
    # Halo first (widest), so the keyline and glyphs sit on top of it.
    if not light and fh >= 16:
        stroke(max(3.0, fh * 0.30), QColor(r, g, b, 34))
    stroke(max(2.4, fh * 0.17), QColor(r, g, b, 78))
    stroke(max(1.6, fh * 0.075), QColor(0, 0, 0, 205))

    # Core: lightened toward white but still recognisably the theme colour.
    core = QColor(r + (255 - r) * 38 // 100, g + (255 - g) * 38 // 100,
                  b + (255 - b) * 38 // 100, core_alpha)
    p.setPen(Qt.NoPen)
    p.fillPath(path, core)
    p.restore()


def _bump_scale(elapsed_ms: float) -> float:
    """Ease the bounce: 1.0 → SCORE_BUMP_MAX at the halfway point → 1.0."""
    if elapsed_ms <= 0 or elapsed_ms >= SCORE_BUMP_MS:
        return 1.0
    t = elapsed_ms / SCORE_BUMP_MS  # 0..1
    if t < 0.5:
        k = t / 0.5  # 0..1
    else:
        k = (1.0 - t) / 0.5  # 1..0
    return 1.0 + (SCORE_BUMP_MAX - 1.0) * k


class BoardView(QWidget):
    def __init__(self, game: Game, theme: Theme, parent=None) -> None:
        super().__init__(parent)
        self.game = game
        self.theme = theme
        self.effects = EffectLayer()
        # Widget itself must also be translucent — WA_TranslucentBackground on
        # the top-level window doesn't propagate to child widgets, so without
        # these two the child paints its default background as a visible rect.
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setMinimumSize(30, 40)
        self._score: float = 0.0
        self._score_bump_start_ms: float = -1.0
        self._multiplier: float = 1.0
        self._last_speed_line_ms: float = 0.0
        # Glint position for the cell currently being painted (None = off).
        self._shimmer_pos: Optional[float] = None
        self._shimmer_origin: Tuple[int, int] = (0, 0)
        # Rendered block sprites, keyed by everything that affects the look.
        self._sprites: dict = {}
        # True while the user is playing by hand (shows the MANUAL tag).
        self._manual_tag = False

    def set_theme(self, theme: Theme) -> None:
        self.theme = theme
        self.update()

    def set_score(self, score: float) -> None:
        if score > self._score + 0.01:
            self._score_bump_start_ms = time.monotonic() * 1000
        self._score = score

    def set_multiplier(self, m: float) -> None:
        if abs(m - self._multiplier) > 0.02:
            self._multiplier = m
            self.update()

    # ---- geometry ---------------------------------------------------------
    def _cell_size(self) -> int:
        total_cols = HOLD_W_CELLS + BOARD_W + PREVIEW_W_CELLS
        total_rows = max(BOARD_H, 16)
        w = self.width() // total_cols
        h = self.height() // total_rows
        return max(1, min(w, h))

    def _board_origin(self, cell: int) -> tuple:
        # Horizontally centered, bottom-anchored: blocks appear to pile up on
        # whatever the widget is resting on (taskbar, desktop, other windows).
        total_w = (HOLD_W_CELLS + BOARD_W + PREVIEW_W_CELLS) * cell
        ox = (self.width() - total_w) // 2
        oy = self.height() - BOARD_H * cell
        return ox, oy

    def _board_rect(self, cell: int):
        ox, oy = self._board_origin(cell)
        return ox + HOLD_W_CELLS * cell, oy, BOARD_W * cell, BOARD_H * cell

    # ---- painting ---------------------------------------------------------
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, False)
        cell = self._cell_size()
        bx, by, bw, bh = self._board_rect(cell)

        # Screen shake moves everything except the score text, which stays
        # put so the eye has an anchor.
        sx, sy = self.effects.shake_offset()
        painter.save()
        if sx or sy:
            painter.translate(sx, sy)

        # Most themes paint no playfield at all — blocks float against
        # whatever is behind the widget (desktop, taskbar). Retro is the
        # exception: it paints the pale LCD screen the blocks live on.
        if self.theme.panel:
            self._draw_panel(painter, bx, by, bw, bh, cell)
        elif self.theme.rail_rgb is not None:
            self._draw_rails(painter, bx, by, bw, bh)

        self._spawn_speed_lines(bx, by, bw, bh, cell)
        self.effects.draw_under(painter)

        self._shimmer_pos = self._shimmer_position(bw + bh)
        self._shimmer_origin = (bx, by)
        self._draw_stack(painter, bx, by, cell)
        if self.game.piece is not None:
            self._draw_ghost(painter, bx, by, cell, self.game.piece)
            self._draw_piece(painter, bx, by, cell, self.game.piece)
        self._shimmer_pos = None

        ox, oy = self._board_origin(cell)
        self._draw_hold(painter, ox, oy, cell)
        self._draw_preview(painter, ox + (HOLD_W_CELLS + BOARD_W) * cell, oy, cell)

        self.effects.draw(painter, self.width(), self.height())
        painter.restore()
        self._draw_score_overlay(painter, bx, by, bw, bh)
        self._draw_callouts(painter, bw)

    # ---- ambience ---------------------------------------------------------
    def _draw_rails(self, p: QPainter, bx: int, by: int, bw: int, bh: int) -> None:
        """Hint at the well: two side rails that fade out upward and a floor
        line that fades out toward its ends. Light enough to vanish into the
        desktop, present enough that pieces have something to fall *into*."""
        r, g, b = self.theme.rail_rgb
        top = by + bh * 0.35
        for x in (bx - 2, bx + bw + 1):
            grad = QLinearGradient(0, top, 0, by + bh)
            grad.setColorAt(0.0, QColor(r, g, b, 0))
            grad.setColorAt(1.0, QColor(r, g, b, 95))
            p.fillRect(QRectF(x, top, 1, by + bh - top), grad)
        floor = QLinearGradient(bx - 2, 0, bx + bw + 2, 0)
        floor.setColorAt(0.0, QColor(r, g, b, 0))
        floor.setColorAt(0.5, QColor(r, g, b, 120))
        floor.setColorAt(1.0, QColor(r, g, b, 0))
        p.fillRect(QRectF(bx - 2, by + bh - 1, bw + 4, 1), floor)

    def _spawn_speed_lines(self, bx: int, by: int, bw: int, bh: int, cell: int) -> None:
        """While the typing multiplier runs hot, streaks rise through the
        well — the faster the typing, the denser the stream."""
        m = self._multiplier
        if m < SPEED_LINES_FROM or bw < 60:
            return
        now = time.monotonic() * 1000
        heat = min(1.0, (m - SPEED_LINES_FROM) / (SPEED_LINES_FULL - SPEED_LINES_FROM))
        interval = 90 - 70 * heat  # ms between streaks: 90 → 20
        if now - self._last_speed_line_ms < interval:
            return
        self._last_speed_line_ms = now
        lo, hi = self.theme.multiplier_low_rgb, self.theme.multiplier_high_rgb
        rgb = tuple(int(lo[i] + (hi[i] - lo[i]) * heat) for i in range(3))
        self.effects.speed_line(
            bx + random.uniform(0, bw), by + bh - random.uniform(0, bh * 0.35),
            cell * random.uniform(1.2, 2.6), rgb)

    def _shimmer_position(self, span: int) -> Optional[float]:
        """Diagonal coordinate (px along x+y) of the glint, or None between
        sweeps."""
        if not self.theme.shimmer:
            return None
        t = (time.monotonic() * 1000) % SHIMMER_PERIOD_MS
        if t > SHIMMER_SWEEP_MS:
            return None
        return (t / SHIMMER_SWEEP_MS) * (span * 1.25) - span * 0.125

    def _draw_callouts(self, p: QPainter, bw: int) -> None:
        if not self.effects.callouts:
            return
        now_ms = time.monotonic() * 1000
        theme = self.theme
        base_pt = max(7.0, min(30.0, bw / 9.5))
        for c in self.effects.callouts:
            t = c.progress(now_ms)
            if c.banner:
                # Pop in with a little overshoot, hold, then fade while rising.
                if t < 0.10:
                    scale = 0.5 + 0.75 * (t / 0.10)
                elif t < 0.20:
                    scale = 1.25 - 0.25 * ((t - 0.10) / 0.10)
                else:
                    scale = 1.0
                alpha = 1.0 if t < 0.6 else max(0.0, 1.0 - (t - 0.6) / 0.4)
            else:
                scale = 0.62
                alpha = 1.0 if t < 0.4 else max(0.0, 1.0 - (t - 0.4) / 0.6)
            if alpha <= 0.02:
                continue
            y = c.y - c.rise * (1.0 - (1.0 - t) ** 2)
            p.save()
            p.setOpacity(alpha)
            for text, rel in c.lines:
                font = QFont()
                font.setFamilies(_BANNER_FAMILIES)
                font.setBold(True)
                font.setItalic(c.banner)
                # Shrink to fit: a banner may spill past the well a little,
                # but never past the widget.
                pt = base_pt * rel * scale
                font.setPointSizeF(max(5.0, pt))
                p.setFont(font)
                fm = p.fontMetrics()
                tw = fm.horizontalAdvance(text)
                limit = min(self.width() - 8, bw * 1.3)
                if tw > limit and tw > 0:
                    font.setPointSizeF(max(5.0, pt * limit / tw))
                    p.setFont(font)
                    fm = p.fontMetrics()
                    tw = fm.horizontalAdvance(text)
                tx = int(c.x - tw / 2)
                ty = int(y + fm.ascent() / 2)
                if theme.text_glow:
                    _draw_neon_text(p, tx, ty, text, c.rgb, light=True)
                else:
                    _draw_outlined_text(
                        p, tx, ty, text, QColor(c.rgb[0], c.rgb[1], c.rgb[2]),
                        outline_rgb=theme.text_outline_rgb, outline_alpha=230)
                y += fm.height() * 0.92
            p.restore()

    def _draw_score_overlay(self, p: QPainter, bx: int, by: int, bw: int, bh: int) -> None:
        if bw < 30 or bh < 30:
            return  # too tiny to show readable text
        text = self._format_score(self._score)

        now_ms = time.monotonic() * 1000
        elapsed = now_ms - self._score_bump_start_ms if self._score_bump_start_ms > 0 else SCORE_BUMP_MS
        scale = _bump_scale(elapsed)
        if elapsed < SCORE_BUMP_MS:
            # Repaint next frame to continue the animation smoothly.
            self.update()

        # Base size scales with the board width so the overlay feels part of the game.
        base_pt = max(8, min(48, bw // 7))
        font = QFont()
        font.setFamily("Consolas")
        font.setPointSize(int(base_pt * scale))
        font.setBold(True)
        p.setFont(font)

        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(text)
        th = fm.height()
        cx = bx + bw // 2
        ty = by + int(bh * 0.12) + th // 2  # near top of playfield

        theme = self.theme
        score_rgb = theme.score_rgb
        if theme.text_glow:
            _draw_neon_text(p, cx - tw // 2, ty, text, score_rgb)
        else:
            # Bump glow: stronger color during bounce, softer when resting.
            glow_strength = int(60 + 120 * (scale - 1.0) / (SCORE_BUMP_MAX - 1.0)) if scale > 1.0 else 60
            main = QColor(score_rgb[0], score_rgb[1], score_rgb[2],
                          180 + min(60, glow_strength))
            _draw_outlined_text(p, cx - tw // 2, ty, text, main,
                                outline_rgb=theme.text_outline_rgb)

        # Always-visible multiplier readout right under the score. Color
        # interpolates between theme-defined low/high endpoints with speed.
        m = self._multiplier
        mfont = QFont()
        mfont.setFamily("Consolas")
        # Bumped from base_pt//2 → ~62%. The old size sat just at the edge of
        # legible at small board scales and got swamped by the neon halo.
        mfont.setPointSize(max(9, base_pt * 5 // 8))
        mfont.setBold(True)
        p.setFont(mfont)
        # In manual play the multiplier is pinned at 1× — show the mode instead.
        mtext = "MANUAL" if self._manual_tag else f"×{m:.1f}"
        mfm = p.fontMetrics()
        mtw = mfm.horizontalAdvance(mtext)
        frac = max(0.0, min(1.0, (m - 1.0) / 7.0))
        lo, hi = theme.multiplier_low_rgb, theme.multiplier_high_rgb
        mr = int(lo[0] + (hi[0] - lo[0]) * frac)
        mg = int(lo[1] + (hi[1] - lo[1]) * frac)
        mb = int(lo[2] + (hi[2] - lo[2]) * frac)
        if theme.text_glow:
            _draw_neon_text(p, cx - mtw // 2, ty + th - 2, mtext, (mr, mg, mb))
        else:
            malpha = int(230 + 25 * frac)
            _draw_outlined_text(p, cx - mtw // 2, ty + th - 2, mtext,
                                QColor(mr, mg, mb, malpha),
                                outline_rgb=theme.text_outline_rgb)

    @staticmethod
    def _format_score(score: float) -> str:
        if score >= 1_000_000:
            return f"{score / 1_000_000:.2f}M"
        if score >= 10_000:
            return f"{score / 1_000:.1f}k"
        return f"{int(score)}"

    def _draw_stack(self, p: QPainter, ox: int, oy: int, cell: int) -> None:
        grid = self.game.board.grid
        # Only rows BUFFER .. BUFFER+BOARD_H-1 are visible.
        for y in range(BOARD_H):
            row = grid[y + BUFFER]
            for x in range(BOARD_W):
                kind = row[x]
                if kind is None:
                    continue
                self._draw_cell(p, ox + x * cell, oy + y * cell, cell, kind, alpha=255)

    def _draw_piece(self, p: QPainter, ox: int, oy: int, cell: int, piece: Piece) -> None:
        for mx, my in piece.minos():
            vy = my - BUFFER
            if vy < 0 or vy >= BOARD_H:
                continue
            self._draw_cell(p, ox + mx * cell, oy + vy * cell, cell, piece.kind, alpha=255)

    def _draw_ghost(self, p: QPainter, ox: int, oy: int, cell: int, piece: Piece) -> None:
        # Find ghost landing.
        ghost = piece.clone()
        while True:
            test = ghost.clone()
            test.y += 1
            collides = False
            for x, y in test.minos():
                if x < 0 or x >= BOARD_W or y >= TOTAL_H:
                    collides = True
                    break
                if y >= 0 and self.game.board.grid[y][x] is not None:
                    collides = True
                    break
            if collides:
                break
            ghost = test
        for mx, my in ghost.minos():
            vy = my - BUFFER
            if vy < 0 or vy >= BOARD_H:
                continue
            self._draw_cell(p, ox + mx * cell, oy + vy * cell, cell, piece.kind, alpha=self.theme.ghost_alpha, ghost=True)

    def _draw_cell(self, p: QPainter, x: int, y: int, cell: int, kind: str, alpha: int = 255, ghost: bool = False) -> None:
        rgb = self.theme.block_colors[kind]
        if ghost:
            if self.theme.ghost_style == 'outline':
                self._draw_ghost_outline(p, x, y, cell, rgb, alpha)
            else:
                p.fillRect(x, y, cell, cell, QColor(rgb[0], rgb[1], rgb[2], alpha))
            return
        # Blocks are drawn from a sprite cache: the layered, antialiased
        # styles (neon bloom, ember glow) cost far too much to rebuild for
        # ~100 cells every frame, and a block's look depends only on
        # (theme, colour, size, alpha) — plus a pulse step for ember.
        level = 0
        if self.theme.block_style == 'ember':
            # Each cell breathes on its own phase (derived from its position).
            pulse = 0.5 + 0.5 * math.sin(time.monotonic() * 2.1 + x * 0.37 + y * 0.23)
            level = int(pulse * (EMBER_PULSE_STEPS - 1) + 0.5)
        pad = cell // 3 + 2  # room for halos that spill past the cell
        p.drawPixmap(x - pad, y - pad, self._cell_sprite(rgb, cell, alpha, level, pad))
        pos = self._shimmer_pos
        if pos is not None:
            self._draw_shimmer(p, x, y, cell, pos)

    def _cell_sprite(self, rgb: tuple, cell: int, alpha: int, level: int,
                     pad: int) -> QPixmap:
        dpr = self.devicePixelRatioF()
        key = (self.theme.name, rgb, cell, alpha, level, dpr)
        sprite = self._sprites.get(key)
        if sprite is not None:
            return sprite
        if len(self._sprites) > 600:
            self._sprites.clear()  # resized / re-themed a lot; start over
        side = cell + 2 * pad
        sprite = QPixmap(int(side * dpr), int(side * dpr))
        sprite.setDevicePixelRatio(dpr)
        sprite.fill(QColor(0, 0, 0, 0))
        sp = QPainter(sprite)
        style = self.theme.block_style
        if style == 'soft':
            self._draw_cell_soft(sp, pad, pad, cell, rgb, alpha)
        elif style == 'ember':
            self._draw_cell_ember(sp, pad, pad, cell, rgb, alpha,
                                  0.64 + 0.36 * level / (EMBER_PULSE_STEPS - 1))
        elif style == 'flat':
            self._draw_cell_flat(sp, pad, pad, cell, rgb, alpha)
        elif style == 'candy':
            self._draw_cell_candy(sp, pad, pad, cell, rgb, alpha)
        elif style == 'neon':
            self._draw_cell_neon(sp, pad, pad, cell, rgb, alpha)
        elif style == 'glass':
            self._draw_cell_glass(sp, pad, pad, cell, rgb, alpha)
        elif style == 'lcd':
            self._draw_cell_lcd(sp, pad, pad, cell, rgb, alpha)
        else:
            self._draw_cell_bevel(sp, pad, pad, cell, rgb, alpha)
        sp.end()
        self._sprites[key] = sprite
        return sprite

    def _draw_shimmer(self, p: QPainter, x: int, y: int, cell: int, pos: float) -> None:
        """One cell's share of the glint: brightest where the sweep line
        crosses the cell's centre, gone a few cells either side."""
        ox, oy = self._shimmer_origin
        d = abs((x - ox) + (y - oy) + cell - pos)
        reach = cell * 2.2
        if d >= reach:
            return
        a = int(120 * (1.0 - d / reach) ** 2)
        if a <= 2:
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        path = QPainterPath()
        rad = max(2.0, cell / 4.5)
        path.addRoundedRect(QRectF(x + 0.5, y + 0.5, cell - 1.0, cell - 1.0), rad, rad)
        p.fillPath(path, QColor(255, 255, 255, a))
        p.restore()

    def _draw_cell_soft(self, p: QPainter, x: int, y: int, cell: int,
                        rgb: tuple, alpha: int) -> None:
        """Ambient's block: a soft pastel tile. Gently rounded, a whisper of
        top-to-bottom gradient, a pale top edge, and a thin darker outline so
        the pastels don't dissolve into a white wallpaper."""
        if cell < 8:
            p.fillRect(x, y, cell, cell, QColor(rgb[0], rgb[1], rgb[2], alpha))
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        rad = max(1.5, cell / 6.5)
        body = QRectF(x + 0.5, y + 0.5, cell - 1.0, cell - 1.0)
        path = QPainterPath()
        path.addRoundedRect(body, rad, rad)
        grad = QLinearGradient(x, y, x, y + cell)
        grad.setColorAt(0.0, QColor(min(255, rgb[0] + 26), min(255, rgb[1] + 26),
                                    min(255, rgb[2] + 26), alpha))
        grad.setColorAt(1.0, QColor(rgb[0] * 84 // 100, rgb[1] * 84 // 100,
                                    rgb[2] * 86 // 100, alpha))
        p.fillPath(path, grad)
        pen = QPen(QColor(rgb[0] * 50 // 100, rgb[1] * 50 // 100,
                          rgb[2] * 55 // 100, 150 * alpha // 255))
        pen.setWidthF(1.0)
        p.setPen(pen)
        p.drawPath(path)
        p.fillRect(QRectF(x + rad + 0.5, y + 1.5, cell - 2 * rad - 1.0, 1.0),
                   QColor(255, 255, 255, 110 * alpha // 255))
        p.restore()

    def _draw_cell_ember(self, p: QPainter, x: int, y: int, cell: int,
                         rgb: tuple, alpha: int, pulse: float) -> None:
        """Forge block: a coal that is hot inside. Dark crust, heat welling
        up from the base, a glowing rim, and a slow per-cell breathing so the
        stack smoulders instead of sitting still."""
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        rad = max(1.5, cell / 6.0)
        # Heat haze around the block; also the dark anchor on pale wallpapers.
        halo = QPainterPath()
        hr = max(1.5, cell / 7.0)
        halo.addRoundedRect(QRectF(x - hr, y - hr, cell + 2 * hr, cell + 2 * hr),
                            rad + hr, rad + hr)
        p.fillPath(halo, QColor(20, 6, 4, 70 * alpha // 255))
        p.fillPath(halo, QColor(rgb[0], rgb[1] * 60 // 100, rgb[2] * 30 // 100,
                                int(46 * pulse) * alpha // 255))

        body = QPainterPath()
        body.addRoundedRect(QRectF(x + 0.5, y + 0.5, cell - 1.0, cell - 1.0), rad, rad)
        grad = QLinearGradient(x, y, x, y + cell)
        grad.setColorAt(0.0, QColor(34, 20, 18, alpha))
        grad.setColorAt(0.5, QColor(rgb[0] * 34 // 100, rgb[1] * 22 // 100,
                                    rgb[2] * 16 // 100, alpha))
        k = int(100 * pulse)
        grad.setColorAt(1.0, QColor(rgb[0] * k // 100, rgb[1] * k // 110,
                                    rgb[2] * k // 130, alpha))
        p.fillPath(body, grad)

        pen = QPen(QColor(rgb[0], rgb[1], rgb[2], int(235 * pulse) * alpha // 255))
        pen.setWidthF(1.3 if cell >= 13 else 1.0)
        p.setPen(pen)
        p.drawPath(body)
        if cell >= 11:
            # The hottest seam, along the base.
            p.fillRect(QRectF(x + rad, y + cell - 3.0, cell - 2 * rad, 1.2),
                       QColor(255, min(255, rgb[1] + 90), min(255, rgb[2] + 90),
                              int(210 * pulse) * alpha // 255))
        p.restore()

    def _draw_cell_flat(self, p: QPainter, x: int, y: int, cell: int,
                        rgb: tuple, alpha: int) -> None:
        """Ink block: one flat tone, crisp dark keyline, a gutter between
        cells. No gradient, no gloss — the restraint is the style."""
        if cell < 8:
            p.fillRect(x, y, cell, cell, QColor(rgb[0], rgb[1], rgb[2], alpha))
            return
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        rad = max(1.5, cell / 7.0)
        path = QPainterPath()
        path.addRoundedRect(QRectF(x + 1.0, y + 1.0, cell - 2.0, cell - 2.0), rad, rad)
        p.fillPath(path, QColor(rgb[0], rgb[1], rgb[2], alpha))
        pen = QPen(QColor(12, 12, 14, 215 * alpha // 255))
        pen.setWidthF(1.2)
        p.setPen(pen)
        p.drawPath(path)
        p.restore()

    def _draw_cell_bevel(self, p: QPainter, x: int, y: int, cell: int,
                         rgb: tuple, alpha: int) -> None:
        base = QColor(rgb[0], rgb[1], rgb[2], alpha)
        p.fillRect(x, y, cell, cell, base)
        # Highlight edge (top + left)
        hi = QColor(min(255, rgb[0] + 60), min(255, rgb[1] + 60), min(255, rgb[2] + 60), alpha)
        p.fillRect(x, y, cell, 2, hi)
        p.fillRect(x, y, 2, cell, hi)
        # Shadow edge (bottom + right)
        sh = QColor(max(0, rgb[0] - 60), max(0, rgb[1] - 60), max(0, rgb[2] - 60), alpha)
        p.fillRect(x, y + cell - 2, cell, 2, sh)
        p.fillRect(x + cell - 2, y, 2, cell, sh)

    def _draw_ghost_outline(self, p: QPainter, x: int, y: int, cell: int,
                            rgb: tuple, alpha: int) -> None:
        """Hollow frame ghost — reads as a target slot, not a faded block.
        Drawn per mino, so shared edges between minos double up slightly;
        that grid-like seam is fine (it's how most modern clients render)."""
        t = 2 if cell >= 12 else 1
        # Dark underlay one pixel proud of the colored frame, so the ghost
        # stays visible when the piece color matches the wallpaper.
        d = QColor(0, 0, 0, 110 * alpha // 255)
        p.fillRect(x, y, cell, t + 2, d)
        p.fillRect(x, y + cell - t - 2, cell, t + 2, d)
        p.fillRect(x, y, t + 2, cell, d)
        p.fillRect(x + cell - t - 2, y, t + 2, cell, d)
        c = QColor(rgb[0], rgb[1], rgb[2], alpha)
        p.fillRect(x + 1, y + 1, cell - 2, t, c)
        p.fillRect(x + 1, y + cell - 1 - t, cell - 2, t, c)
        p.fillRect(x + 1, y + 1, t, cell - 2, c)
        p.fillRect(x + cell - 1 - t, y + 1, t, cell - 2, c)

    def _draw_cell_candy(self, p: QPainter, x: int, y: int, cell: int,
                         rgb: tuple, alpha: int) -> None:
        """Arcade candy: rounded gradient block with a wet gloss band.
        Layers: soft drop shadow → body gradient (light top, deep bottom)
        → darker outline → top gloss. Reads juicy at 17px, still clean at 8.
        """
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        rad = max(2.0, cell / 4.5)
        body = QRectF(x + 0.5, y + 0.5, cell - 1.0, cell - 1.0)

        # Soft shadow under the block anchors it on bright wallpapers.
        sh = QPainterPath()
        sh.addRoundedRect(body.translated(0, max(1.0, cell / 12)), rad, rad)
        p.fillPath(sh, QColor(20, 10, 30, 70 * alpha // 255))

        grad = QLinearGradient(x, y, x, y + cell)
        grad.setColorAt(0.0, QColor(min(255, rgb[0] + 75), min(255, rgb[1] + 75),
                                    min(255, rgb[2] + 75), alpha))
        grad.setColorAt(0.45, QColor(rgb[0], rgb[1], rgb[2], alpha))
        grad.setColorAt(1.0, QColor(rgb[0] * 62 // 100, rgb[1] * 62 // 100,
                                    rgb[2] * 62 // 100, alpha))
        path = QPainterPath()
        path.addRoundedRect(body, rad, rad)
        p.fillPath(path, grad)

        pen = QPen(QColor(rgb[0] * 45 // 100, rgb[1] * 45 // 100,
                          rgb[2] * 45 // 100, 200 * alpha // 255))
        pen.setWidthF(1.0)
        p.setPen(pen)
        p.drawPath(path)

        # Gloss: bright band across the top third, like light on hard candy.
        if cell >= 9:
            gloss = QPainterPath()
            gloss.addRoundedRect(
                QRectF(x + 2.0, y + 1.5, cell - 4.0, cell * 0.38),
                max(1.0, rad - 1.0), max(1.0, rad - 1.0))
            ggrad = QLinearGradient(x, y, x, y + cell * 0.45)
            ggrad.setColorAt(0.0, QColor(255, 255, 255, 150 * alpha // 255))
            ggrad.setColorAt(1.0, QColor(255, 255, 255, 0))
            p.fillPath(gloss, ggrad)
        p.restore()

    def _draw_cell_neon(self, p: QPainter, x: int, y: int, cell: int,
                        rgb: tuple, alpha: int) -> None:
        """Cyberpunk lit-tube look on a transparent canvas. Three layers:
          1. Dark drop-shadow halo — gives bright wallpapers a local "wall"
             for the colored glow to land on; invisible on dark backgrounds.
          2. Colored bloom — rounded, graded, so the bleed looks like light
             instead of stacked rectangles.
          3. Near-black interior + saturated rim + white tube core.
        Adjacent cells' halos stack into a darker zone (good — reads as a
        single lit object), while empty cells stay fully transparent.
        """
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        rad = max(2.0, cell / 5.0)

        def rpath(r: float) -> QPainterPath:
            pp = QPainterPath()
            pp.addRoundedRect(QRectF(x - r, y - r, cell + 2 * r, cell + 2 * r),
                              rad + r, rad + r)
            return pp

        # Layer 1: dark backstop, reaching past the colored bloom.
        sh_r = max(2, cell // 4)
        for r, base_a in ((sh_r, 36), (sh_r * 0.55, 80)):
            sa = base_a * alpha // 255
            p.fillPath(rpath(r), QColor(4, 2, 12, sa))
        # Layer 2: colored bloom, tighter than the shadow so the dark outer
        # ring frames the lit inner ring.
        glow_r = max(2, cell // 6)
        for r, base_a in ((glow_r, 56), (glow_r * 0.45, 120)):
            ga = base_a * alpha // 255
            p.fillPath(rpath(r), QColor(rgb[0], rgb[1], rgb[2], ga))

        # Layer 3: the tube. Near-black glass with a faint vertical lift...
        body = QPainterPath()
        body.addRoundedRect(QRectF(x + 0.5, y + 0.5, cell - 1.0, cell - 1.0),
                            rad, rad)
        if cell >= 10:
            grad = QLinearGradient(x, y, x, y + cell)
            grad.setColorAt(0.0, QColor(rgb[0] * 30 // 100, rgb[1] * 30 // 100,
                                        rgb[2] * 30 // 100, alpha))
            grad.setColorAt(1.0, QColor(rgb[0] * 14 // 100, rgb[1] * 14 // 100,
                                        rgb[2] * 14 // 100, alpha))
            p.fillPath(body, grad)
            # ...a fully saturated rim (the colored glass edge)...
            pen = QPen(QColor(rgb[0], rgb[1], rgb[2], alpha))
            pen.setWidthF(1.6 if cell >= 14 else 1.0)
            p.setPen(pen)
            p.drawPath(body)
            # ...and the white-hot gas core just inside the rim.
            if cell >= 14:
                core = QPainterPath()
                inset = 2.4
                core.addRoundedRect(
                    QRectF(x + inset, y + inset,
                           cell - 2 * inset, cell - 2 * inset),
                    max(1.0, rad - 1.5), max(1.0, rad - 1.5))
                cpen = QPen(QColor(min(255, rgb[0] + 170),
                                   min(255, rgb[1] + 170),
                                   min(255, rgb[2] + 170), 215 * alpha // 255))
                cpen.setWidthF(1.0)
                p.setPen(cpen)
                p.drawPath(core)
        else:
            # Tiny cells: solid lit fill, no room for tube anatomy.
            p.fillPath(body, QColor(rgb[0], rgb[1], rgb[2], alpha))
        p.restore()

    def _draw_cell_glass(self, p: QPainter, x: int, y: int, cell: int,
                         rgb: tuple, alpha: int) -> None:
        """Frosted ice: translucent body (the wallpaper shows through),
        bright top rim where light enters, darker base edge. A thin cool
        outline keeps the pane legible on white backgrounds."""
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        rad = max(2.0, cell / 4.0)
        body = QRectF(x + 0.5, y + 0.5, cell - 1.0, cell - 1.0)
        path = QPainterPath()
        path.addRoundedRect(body, rad, rad)

        grad = QLinearGradient(x, y, x, y + cell)
        grad.setColorAt(0.0, QColor(min(255, rgb[0] + 28), min(255, rgb[1] + 28),
                                    min(255, rgb[2] + 28), 225 * alpha // 255))
        grad.setColorAt(0.55, QColor(rgb[0], rgb[1], rgb[2], 188 * alpha // 255))
        grad.setColorAt(1.0, QColor(rgb[0] * 72 // 100, rgb[1] * 74 // 100,
                                    min(255, rgb[2] * 86 // 100 + 14),
                                    205 * alpha // 255))
        p.fillPath(path, grad)

        # Cool dark outline — the anchor that survives bright wallpapers.
        pen = QPen(QColor(14, 30, 56, 195 * alpha // 255))
        pen.setWidthF(1.0)
        p.setPen(pen)
        p.drawPath(path)

        # Light enters from above: crisp white top rim...
        if cell >= 8:
            rim = QPainterPath()
            rim.addRoundedRect(QRectF(x + 1.5, y + 1.5, cell - 3.0,
                                      max(1.5, cell / 8.0)),
                               max(1.0, rad - 1.0), max(1.0, rad - 1.0))
            p.fillPath(rim, QColor(255, 255, 255, 150 * alpha // 255))
            # ...and pools into blue shadow at the base of the pane.
            p.fillRect(int(x + 2), int(y + cell - 2), cell - 4, 1,
                       QColor(24, 48, 88, 130 * alpha // 255))
        p.restore()

    def _draw_cell_lcd(self, p: QPainter, x: int, y: int, cell: int,
                       rgb: tuple, alpha: int) -> None:
        """DMG block: solid ink pixel with a 1px LCD gap and, on larger
        cells, the classic pale inner outline that makes GB tetrominoes read
        as little frames."""
        g = 1 if cell >= 8 else 0
        p.fillRect(x + g, y + g, cell - 2 * g, cell - 2 * g,
                   QColor(rgb[0], rgb[1], rgb[2], alpha))
        if cell >= 11:
            pale = self.theme.bg_rgb
            pa = 170 * alpha // 255
            ins = g + 2
            inner = cell - 2 * ins
            c = QColor(pale[0], pale[1], pale[2], pa)
            p.fillRect(x + ins, y + ins, inner, 1, c)
            p.fillRect(x + ins, y + ins + inner - 1, inner, 1, c)
            p.fillRect(x + ins, y + ins, 1, inner, c)
            p.fillRect(x + ins + inner - 1, y + ins, 1, inner, c)

    def _draw_panel(self, p: QPainter, bx: int, by: int, bw: int, bh: int,
                    cell: int) -> None:
        """Retro LCD screen behind the playfield: pale pea-green pane, darker
        bezel, and the faint pixel grid every real LCD has."""
        theme = self.theme
        pad = max(3, cell // 2)
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        pane = QRectF(bx - pad, by - pad, bw + 2 * pad, bh + 2 * pad)
        path = QPainterPath()
        path.addRoundedRect(pane, 6.0, 6.0)
        p.fillPath(path, QColor(theme.bg_rgb[0], theme.bg_rgb[1],
                                theme.bg_rgb[2], theme.bg_alpha))
        pen = QPen(QColor(56, 72, 14, 235))
        pen.setWidthF(2.0)
        p.setPen(pen)
        p.drawPath(path)
        p.restore()
        # Pixel grid, clipped to the board area so it never crosses the bezel.
        grid_c = QColor(15, 56, 15, 14)
        for gx in range(1, BOARD_W):
            p.fillRect(bx + gx * cell, by, 1, bh, grid_c)
        for gy in range(1, BOARD_H):
            p.fillRect(bx, by + gy * cell, bw, 1, grid_c)

    def _draw_hold(self, p: QPainter, ox: int, oy: int, cell: int) -> None:
        kind = self.game.hold
        if kind is None:
            return
        self._draw_mini_piece(p, ox, oy, cell, kind, dim=self.game.hold_used)

    def _draw_preview(self, p: QPainter, ox: int, oy: int, cell: int) -> None:
        queue = self.game.bag.peek(PREVIEW_COUNT)
        for i, kind in enumerate(queue):
            self._draw_mini_piece(p, ox, oy + i * 3 * cell, cell, kind, dim=False)

    def _draw_mini_piece(self, p: QPainter, ox: int, oy: int, cell: int, kind: str, dim: bool) -> None:
        minos = SHAPES[kind][0]
        min_dx = min(m[0] for m in minos)
        max_dx = max(m[0] for m in minos)
        min_dy = min(m[1] for m in minos)
        max_dy = max(m[1] for m in minos)
        w_cells = max_dx - min_dx + 1
        h_cells = max_dy - min_dy + 1
        # Center in a 4x3 area
        scale = int(cell * 0.72)
        area_w = 4 * scale
        area_h = 3 * scale
        off_x = ox + (HOLD_W_CELLS * cell - area_w) // 2 + (4 - w_cells) * scale // 2
        off_y = oy + cell // 2 + (3 - h_cells) * scale // 2
        alpha = 100 if dim else 255
        # Retro: minis float outside the LCD pane — give each its own chip
        # of screen so the ink stays legible against the desktop.
        if self.theme.panel:
            pale = self.theme.bg_rgb
            p.save()
            p.setRenderHint(QPainter.Antialiasing, True)
            chip = QPainterPath()
            chip.addRoundedRect(
                QRectF(off_x - 4, off_y - 4,
                       w_cells * scale + 8, h_cells * scale + 8), 4.0, 4.0)
            p.fillPath(chip, QColor(pale[0], pale[1], pale[2],
                                    self.theme.bg_alpha))
            p.restore()
        # Route through the themed cell renderer so the preview carries the
        # same identity as the board (candy stays candy, neon glows).
        for dx, dy in minos:
            x = off_x + (dx - min_dx) * scale
            y = off_y + (dy - min_dy) * scale
            self._draw_cell(p, x, y, scale, kind, alpha=alpha)

    # ---- mode ------------------------------------------------------------
    def announce_mode(self, manual: bool) -> None:
        """Banner for the hand-off between the AI and the user, and the
        small persistent tag that marks manual play."""
        self._manual_tag = manual
        cell = self._cell_size()
        bx, by, bw, bh = self._board_rect(cell)
        lines = ([("YOUR TURN", 1.0), ("←→↓  ↑/Z/X  SPACE  C", 0.5), ("ESC = AUTO", 0.5)]
                 if manual else [("AUTO", 1.0)])
        self.effects.callout(lines, bx + bw / 2, by + bh * 0.42,
                             self.theme.score_rgb, rise=cell * 0.8,
                             life_ms=2600 if manual else 900)

    # ---- effects trigger --------------------------------------------------
    def trigger_lock_effect(self, cells: List[Tuple[int, int]], piece_kind: str) -> None:
        """Brief flash on the cells a piece just locked into."""
        cell = self._cell_size()
        bx, by, _, _ = self._board_rect(cell)
        for gx, gy in cells:
            vy = gy - BUFFER
            if vy < 0 or vy >= BOARD_H:
                continue
            self.effects.flash(bx + gx * cell, by + vy * cell, cell, cell,
                               self.theme.flash_rgb, life_ms=190, peak_alpha=150)

    def trigger_clear_effect(self, rows: List[int], piece_kind: str,
                             t_spin: str = '', combo: int = 0, b2b: int = 0,
                             perfect: bool = False, points: float = 0.0) -> None:
        """Everything that happens when a lock scores: row wipe + particles
        for cleared lines, a banner for anything better than a single, a
        shockwave and a jolt for the big ones, and a points popup."""
        cell = self._cell_size()
        bx, by, bw, bh = self._board_rect(cell)
        theme = self.theme
        rgb = theme.block_colors.get(piece_kind, (255, 255, 255))
        lines = len(rows)
        banner, big = clear_banner(lines, t_spin, combo, b2b, perfect)

        visible = [r - BUFFER for r in rows if 0 <= r - BUFFER < BOARD_H]
        # Spread the particle budget across rows so a quad is a bigger burst
        # than a single, but not four times the draw cost.
        per_cell = max(3, theme.particle_count * 2 // (1 + lines)) if lines else 0
        for vy in visible:
            cy = by + vy * cell + cell // 2
            self.effects.flash(bx, by + vy * cell, bw, cell, theme.flash_rgb,
                               life_ms=300, peak_alpha=215, wipe=True)
            for gx in range(BOARD_W):
                self.effects.burst(theme, bx + gx * cell + cell // 2, cy, rgb,
                                   count=per_cell)

        if visible:
            mid_y = by + (sum(visible) / len(visible) + 0.5) * cell
        else:
            mid_y = by + bh * 0.6
        cx = bx + bw / 2
        if big:
            self.effects.ring(cx, mid_y, rgb, bw * 0.95, cell * (2.0 + lines), life_ms=480,
                              width=max(2.0, cell / 6))
            self.effects.ring(cx, mid_y, theme.flash_rgb, bw * 0.6, cell * (1.2 + lines * 0.6),
                              life_ms=360, width=1.5)
            self.effects.shake(max(2.0, cell * 0.22), 240)
        elif t_spin and lines:
            self.effects.ring(cx, mid_y, rgb, bw * 0.6, cell * 2.0, life_ms=380)

        if banner:
            # Retro's panel is mid-green: only ink reads on it.
            bright = (theme.score_rgb if theme.panel
                      else tuple(min(255, c + 50) for c in rgb))
            # Banners sit in the upper-middle of the well, clear of the score
            # readout above and (usually) the stack below.
            self.effects.callout(banner, cx, by + bh * 0.42, bright,
                                 rise=cell * 1.2, life_ms=1250 if big else 1000)
        if points >= 1:
            self.effects.callout([(f"+{self._format_score(points)}", 1.0)],
                                 cx, mid_y, theme.score_rgb,
                                 rise=cell * 2.2, life_ms=800, banner=False)

    def trigger_collapse_effect(self, grid_snapshot) -> None:
        """Spawn debris from the entire pre-wipe stack and stop showing the
        playfield blocks until the animation ends."""
        cell = self._cell_size()
        bx, by, bw, bh = self._board_rect(cell)
        self.effects.collapse(self.theme, bx, by, cell, BUFFER, grid_snapshot)
        self.effects.flash(bx, by, bw, bh, self.theme.flash_rgb,
                           life_ms=380, peak_alpha=110)
        self.effects.shake(max(3.0, cell * 0.4), 420)

    def trigger_slam_effect(self, cols: List[int], start_row: int, end_row: int,
                            piece_kind: str) -> None:
        """Hard drop: a light beam down each column the piece fell through,
        dust skimming out from the impact, and a short downward jolt."""
        cell = self._cell_size()
        bx, by, bw, bh = self._board_rect(cell)
        rgb = self.theme.block_colors.get(piece_kind, (255, 255, 255))
        if not cols:
            return
        y0 = by + max(0, start_row - BUFFER) * cell
        y1 = by + min(BOARD_H, end_row - BUFFER + 1) * cell
        for col in cols:
            self.effects.beam(bx + col * cell + cell / 2, y0, y1, cell * 0.8, rgb)
        if y1 > by:
            left = bx + cols[0] * cell
            right = bx + (cols[-1] + 1) * cell
            for _ in range(5):
                self.effects.dust(left, y1 - 1, rgb, -1)
                self.effects.dust(right, y1 - 1, rgb, 1)
            self.effects.flash(left, y1 - 2, right - left, 2, self.theme.flash_rgb,
                               life_ms=160, peak_alpha=190)
        # Longer falls hit harder.
        fall = max(0, end_row - start_row)
        self.effects.shake(min(cell * 0.2, 1.0 + fall * 0.12), 150)
