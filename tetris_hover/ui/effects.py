"""Visual effects: particles, flashes, beams, rings, text callouts, shake.

Each theme picks a particle_style; the spawn parameters and the draw shape
both branch on it:
    square   — small solid squares (ambient, mono, retro). The classic.
    confetti — mixed-size candy rects with white sparkles, floaty fall.
    spark    — velocity-aligned streaks that fly fast and die young.
    orb      — soft round motes that drift up like aurora dust.
    ember    — glowing cinders that rise, wobble, and cool from gold to red.

On top of particles the layer keeps a handful of short-lived shape effects —
all plain data with a birth time, drawn from elapsed time, so nothing here
needs a per-frame tick beyond pruning:
    Flash   — a rect that fades out (piece lock) or wipes outward from its
              centre before fading (line clear).
    Beam    — a vertical light trail behind a slammed piece.
    Ring    — an expanding outline, the shockwave of a big clear.
    Callout — the "T-SPIN DOUBLE" style banner, and the "+1200" popups.
Screen shake is a single decaying offset the board view applies to its
painter.
"""
import math
import random
import time
from dataclasses import dataclass
from typing import List, Tuple

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen

from .themes import Theme

RGB = Tuple[int, int, int]

# Hard cap so a burst-heavy moment (a quad at full speed) can't snowball into
# thousands of live particles and drag the frame rate down with it.
MAX_PARTICLES = 900


def _now_ms() -> float:
    return time.monotonic() * 1000


@dataclass
class Particle:
    x: float
    y: float
    vx: float
    vy: float
    rgb: RGB
    born_ms: float
    life_ms: float
    size: int = 4
    gravity: float = 0.15
    style: str = 'square'
    # Per-particle phase for styles that wobble or flicker.
    seed: float = 0.0

    def alive(self, now_ms: float) -> bool:
        return (now_ms - self.born_ms) < self.life_ms

    def alpha(self, now_ms: float) -> int:
        t = (now_ms - self.born_ms) / self.life_ms
        return max(0, min(255, int(255 * (1 - t))))


@dataclass
class Flash:
    x: float
    y: float
    w: float
    h: float
    rgb: RGB
    born_ms: float
    life_ms: float
    peak_alpha: int = 200
    # True = wipe: the rect opens outward from its horizontal centre during
    # the first third of its life, then fades. False = plain fade.
    wipe: bool = False


@dataclass
class Beam:
    x: float
    y0: float
    y1: float
    w: float
    rgb: RGB
    born_ms: float
    life_ms: float


@dataclass
class Ring:
    x: float
    y: float
    rgb: RGB
    born_ms: float
    life_ms: float
    max_rx: float
    max_ry: float
    width: float = 2.0


@dataclass
class Callout:
    """Banner text. `lines` is [(text, relative size)], drawn stacked and
    centred on (x, y). `rise` is how far (px) it drifts up over its life."""
    lines: List[Tuple[str, float]]
    x: float
    y: float
    rgb: RGB
    born_ms: float
    life_ms: float
    rise: float
    # Banner = bold pop-in with overshoot; popup = small quiet riser.
    banner: bool = True

    def progress(self, now_ms: float) -> float:
        return max(0.0, min(1.0, (now_ms - self.born_ms) / self.life_ms))


def _ease_out(t: float) -> float:
    return 1.0 - (1.0 - t) * (1.0 - t)


class EffectLayer:
    def __init__(self) -> None:
        self.particles: List[Particle] = []
        self.flashes: List[Flash] = []
        self.beams: List[Beam] = []
        self.rings: List[Ring] = []
        self.callouts: List[Callout] = []
        self._shake_amp = 0.0
        self._shake_born_ms = 0.0
        self._shake_life_ms = 1.0

    # ---- spawners ---------------------------------------------------------
    def burst(self, theme: Theme, x: float, y: float, rgb: RGB,
              count: int = -1) -> None:
        now = _now_ms()
        style = theme.particle_style
        if count < 0:
            count = theme.particle_count
        room = MAX_PARTICLES - len(self.particles)
        if room <= 0:
            return
        for _ in range(min(count, room)):
            angle = random.uniform(0, math.tau)
            speed = random.uniform(0.4, 1.6) * theme.particle_speed
            size = 4
            gravity = 0.15
            prgb = rgb
            if style == 'confetti':
                # Candy shrapnel: varied sizes, one in four flashes white,
                # light gravity so pieces tumble instead of plummet.
                size = random.choice((2, 3, 3, 4, 5))
                gravity = 0.09
                if random.random() < 0.25:
                    prgb = (255, 255, 255)
            elif style == 'spark':
                # Fast, hot, brief — embers off a cut neon tube.
                speed *= random.uniform(1.0, 1.6)
                size = 3
                gravity = 0.05
            elif style == 'orb':
                # Aurora dust: slow, buoyant, long-lived.
                speed *= 0.6
                size = random.choice((3, 4, 5))
                gravity = -0.025
            elif style == 'ember':
                # Cinders: kicked out sideways, then carried up by the heat.
                size = random.choice((2, 2, 3, 3, 4))
                gravity = -0.045
            self.particles.append(Particle(
                x=x, y=y,
                vx=speed * math.cos(angle),
                vy=speed * math.sin(angle),
                rgb=prgb,
                born_ms=now,
                life_ms=theme.particle_life_ms * random.uniform(0.7, 1.1),
                size=size,
                gravity=gravity,
                style=style,
                seed=random.uniform(0, math.tau),
            ))

    def trail(self, x: float, y: float, rgb: RGB) -> None:
        """Short-lived, downward-biased particle for slam motion blur."""
        if len(self.particles) >= MAX_PARTICLES:
            return
        self.particles.append(Particle(
            x=x + random.uniform(-3, 3),
            y=y,
            vx=random.uniform(-0.2, 0.2),
            vy=random.uniform(0.4, 1.2),
            rgb=rgb,
            born_ms=_now_ms(),
            life_ms=230,
        ))

    def dust(self, x: float, y: float, rgb: RGB, direction: int) -> None:
        """Impact dust: skims sideways along the surface the piece hit."""
        if len(self.particles) >= MAX_PARTICLES:
            return
        self.particles.append(Particle(
            x=x, y=y,
            vx=direction * random.uniform(0.8, 2.6),
            vy=random.uniform(-0.9, -0.1),
            rgb=rgb,
            born_ms=_now_ms(),
            life_ms=random.uniform(220, 380),
            size=random.choice((2, 3)),
            gravity=0.06,
        ))

    def speed_line(self, x: float, y: float, length: float, rgb: RGB) -> None:
        """Upward streak in the well while the multiplier is running hot."""
        if len(self.particles) >= MAX_PARTICLES:
            return
        self.particles.append(Particle(
            x=x, y=y,
            vx=0.0,
            vy=-random.uniform(5.0, 9.0),
            rgb=rgb,
            born_ms=_now_ms(),
            life_ms=random.uniform(260, 420),
            size=int(length),
            gravity=0.0,
            style='speed',
        ))

    def collapse(self, theme: Theme, bx: int, by: int, cell: int, buffer: int,
                 grid_snapshot: List[List]) -> None:
        """Spawn block-sized debris particles from a pre-wipe grid snapshot."""
        now = _now_ms()
        size = max(2, cell - 2)
        for gy, row in enumerate(grid_snapshot):
            vy = gy - buffer
            if vy < 0 or vy >= len(grid_snapshot) - buffer:
                continue
            for gx, kind in enumerate(row):
                if kind is None:
                    continue
                rgb = theme.block_colors.get(kind, (255, 255, 255))
                cx = bx + gx * cell + cell // 2
                cyp = by + vy * cell + cell // 2
                self.particles.append(Particle(
                    x=cx, y=cyp,
                    vx=random.uniform(-1.2, 1.2),
                    vy=random.uniform(-0.5, 0.8),
                    rgb=rgb,
                    born_ms=now,
                    life_ms=1400,
                    size=size,
                    gravity=0.45,
                ))

    def flash(self, x: float, y: float, w: float, h: float, rgb: RGB,
              life_ms: float = 180, peak_alpha: int = 200,
              wipe: bool = False) -> None:
        self.flashes.append(Flash(x, y, w, h, rgb, _now_ms(), life_ms,
                                  peak_alpha, wipe))

    def beam(self, x: float, y0: float, y1: float, w: float, rgb: RGB,
             life_ms: float = 220) -> None:
        if y1 > y0:
            self.beams.append(Beam(x, y0, y1, w, rgb, _now_ms(), life_ms))

    def ring(self, x: float, y: float, rgb: RGB, max_rx: float, max_ry: float,
             life_ms: float = 420, width: float = 2.0) -> None:
        self.rings.append(Ring(x, y, rgb, _now_ms(), life_ms, max_rx, max_ry, width))

    def callout(self, lines: List[Tuple[str, float]], x: float, y: float,
                rgb: RGB, rise: float, life_ms: float = 1100,
                banner: bool = True) -> None:
        if banner:
            # One banner at a time: a new one replaces the last rather than
            # stacking into an unreadable pile during a fast combo.
            self.callouts = [c for c in self.callouts if not c.banner]
        self.callouts.append(Callout(lines, x, y, rgb, _now_ms(), life_ms,
                                     rise, banner))

    def shake(self, amplitude_px: float, life_ms: float = 180) -> None:
        now = _now_ms()
        # Don't let a small bump cut a bigger shake short.
        if self._current_shake(now) < amplitude_px:
            self._shake_amp = amplitude_px
            self._shake_born_ms = now
            self._shake_life_ms = life_ms

    # ---- queries ----------------------------------------------------------
    def _current_shake(self, now_ms: float) -> float:
        t = (now_ms - self._shake_born_ms) / self._shake_life_ms
        if t < 0 or t >= 1:
            return 0.0
        return self._shake_amp * (1.0 - t) * (1.0 - t)

    def shake_offset(self) -> Tuple[float, float]:
        """Current painter offset. Mostly vertical — a slam pushes the board
        down and it rings back — with a little sideways rattle."""
        now = _now_ms()
        amp = self._current_shake(now)
        if amp < 0.3:
            return 0.0, 0.0
        phase = (now - self._shake_born_ms) / 1000.0 * math.tau * 22.0
        return amp * 0.3 * math.sin(phase * 1.7), amp * math.cos(phase)

    def busy(self) -> bool:
        return bool(self.particles or self.flashes or self.beams
                    or self.rings or self.callouts)

    # ---- simulation -------------------------------------------------------
    def step(self) -> None:
        now_ms = _now_ms()
        alive: List[Particle] = []
        for p in self.particles:
            if not p.alive(now_ms):
                continue
            p.x += p.vx
            p.y += p.vy
            p.vy += p.gravity
            if p.style == 'ember':
                # Heat shimmer: a lazy sideways wobble, and drag so the
                # initial kick dies off and buoyancy takes over.
                p.vx = p.vx * 0.94 + 0.06 * math.sin(now_ms / 140.0 + p.seed)
            alive.append(p)
        self.particles = alive
        if self.flashes:
            self.flashes = [f for f in self.flashes if now_ms - f.born_ms < f.life_ms]
        if self.beams:
            self.beams = [b for b in self.beams if now_ms - b.born_ms < b.life_ms]
        if self.rings:
            self.rings = [r for r in self.rings if now_ms - r.born_ms < r.life_ms]
        if self.callouts:
            self.callouts = [c for c in self.callouts if now_ms - c.born_ms < c.life_ms]

    # ---- drawing ----------------------------------------------------------
    def draw_under(self, painter: QPainter) -> None:
        """Effects that belong behind the blocks: slam beams."""
        if not self.beams:
            return
        now_ms = _now_ms()
        for b in self.beams:
            t = (now_ms - b.born_ms) / b.life_ms
            if t >= 1:
                continue
            k = 1.0 - t
            # The beam thins as it fades, and its tail (top) is always
            # transparent so it reads as motion, not as a column.
            w = b.w * (0.35 + 0.65 * k)
            grad = QLinearGradient(0, b.y0, 0, b.y1)
            grad.setColorAt(0.0, QColor(b.rgb[0], b.rgb[1], b.rgb[2], 0))
            grad.setColorAt(1.0, QColor(min(255, b.rgb[0] + 60),
                                        min(255, b.rgb[1] + 60),
                                        min(255, b.rgb[2] + 60),
                                        int(150 * k)))
            painter.fillRect(QRectF(b.x - w / 2, b.y0, w, b.y1 - b.y0), grad)

    def draw(self, painter: QPainter, width: int, height: int) -> None:
        now_ms = _now_ms()
        for f in self.flashes:
            t = (now_ms - f.born_ms) / f.life_ms
            if t >= 1:
                continue
            if f.wipe:
                open_t = min(1.0, t / 0.3)
                w = f.w * _ease_out(open_t)
                a = f.peak_alpha if t < 0.3 else f.peak_alpha * (1 - (t - 0.3) / 0.7)
                # The wipe also thins toward a line as it dies.
                h = f.h * (1.0 if t < 0.3 else 1 - 0.8 * (t - 0.3) / 0.7)
                painter.fillRect(
                    QRectF(f.x + (f.w - w) / 2, f.y + (f.h - h) / 2, w, h),
                    QColor(f.rgb[0], f.rgb[1], f.rgb[2], int(a)))
            else:
                a = f.peak_alpha * (1 - t) * (1 - t)
                painter.fillRect(QRectF(f.x, f.y, f.w, f.h),
                                 QColor(f.rgb[0], f.rgb[1], f.rgb[2], int(a)))

        if self.rings:
            painter.save()
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setBrush(QColor(0, 0, 0, 0))
            for r in self.rings:
                t = (now_ms - r.born_ms) / r.life_ms
                if t >= 1:
                    continue
                e = _ease_out(t)
                pen = QPen(QColor(r.rgb[0], r.rgb[1], r.rgb[2],
                                  int(220 * (1 - t))))
                pen.setWidthF(max(0.6, r.width * (1 - 0.6 * t)))
                painter.setPen(pen)
                painter.drawEllipse(QPointF(r.x, r.y), r.max_rx * e, r.max_ry * e)
            painter.restore()

        for p in self.particles:
            a = p.alpha(now_ms)
            if a <= 0:
                continue
            if p.style == 'spark':
                self._draw_spark(painter, p, a)
            elif p.style == 'orb':
                self._draw_orb(painter, p, a)
            elif p.style == 'ember':
                self._draw_ember(painter, p, a, now_ms)
            elif p.style == 'speed':
                grad = QLinearGradient(0, p.y, 0, p.y + p.size)
                grad.setColorAt(0.0, QColor(p.rgb[0], p.rgb[1], p.rgb[2], a * 55 // 100))
                grad.setColorAt(1.0, QColor(p.rgb[0], p.rgb[1], p.rgb[2], 0))
                painter.fillRect(QRectF(p.x, p.y, 1.0, p.size), grad)
            else:
                # square + confetti are both rects; confetti varies size/color
                # at spawn time instead of draw time.
                half = p.size // 2
                painter.fillRect(int(p.x) - half, int(p.y) - half, p.size, p.size,
                                 QColor(p.rgb[0], p.rgb[1], p.rgb[2], a))

    @staticmethod
    def _draw_spark(painter: QPainter, p: Particle, a: int) -> None:
        """Streak from the particle back along its velocity: a saturated tail
        with a near-white head, so fast sparks read as light, not confetti."""
        tail_x = p.x - p.vx * 2.4
        tail_y = p.y - p.vy * 2.4
        pen = QPen(QColor(p.rgb[0], p.rgb[1], p.rgb[2], a * 70 // 100))
        pen.setWidthF(2.0)
        painter.setPen(pen)
        painter.drawLine(QPointF(tail_x, tail_y), QPointF(p.x, p.y))
        head = QPen(QColor(min(255, p.rgb[0] + 160), min(255, p.rgb[1] + 160),
                           min(255, p.rgb[2] + 160), a))
        head.setWidthF(1.4)
        painter.setPen(head)
        painter.drawLine(QPointF(p.x - p.vx * 0.8, p.y - p.vy * 0.8),
                         QPointF(p.x, p.y))

    @staticmethod
    def _draw_orb(painter: QPainter, p: Particle, a: int) -> None:
        """Soft mote: dim wide halo under a brighter core, both round."""
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(QColor(0, 0, 0, 0))
        halo = p.size * 1.9
        painter.setBrush(QColor(p.rgb[0], p.rgb[1], p.rgb[2], a * 30 // 100))
        painter.drawEllipse(QPointF(p.x, p.y), halo / 2, halo / 2)
        painter.setBrush(QColor(min(255, p.rgb[0] + 70), min(255, p.rgb[1] + 70),
                                min(255, p.rgb[2] + 70), a))
        painter.drawEllipse(QPointF(p.x, p.y), p.size / 2, p.size / 2)
        painter.restore()

    @staticmethod
    def _draw_ember(painter: QPainter, p: Particle, a: int, now_ms: float) -> None:
        """Cinder: starts white-gold, cools through orange to dull red as it
        ages, and flickers. A dim square halo sells the glow cheaply."""
        t = 1.0 - a / 255.0  # age, 0..1
        r = 255
        g = int(230 - 190 * t)
        b = int(150 * max(0.0, 1.0 - 2.4 * t))
        flick = 0.72 + 0.28 * math.sin(now_ms / 45.0 + p.seed * 3.0)
        aa = int(a * flick)
        s = p.size
        painter.fillRect(QRectF(p.x - s, p.y - s, s * 2, s * 2),
                         QColor(r, max(40, g - 60), 20, aa * 22 // 100))
        painter.fillRect(QRectF(p.x - s / 2, p.y - s / 2, s, s),
                         QColor(r, g, b, aa))
