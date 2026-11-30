"""Heuristic auto-player.

Strategy per piece:
  1. Move generation: breadth-first search over the engine's own action set
     (left / right / cw / ccw with SRS kicks / soft-drop-to-ground) from the
     live piece pose. Every reachable resting pose is found — straight drops,
     tucks under overhangs, and kick-ins — together with the exact action path
     that reaches it, so the plan can never ask for an unreachable placement.
     For T pieces the search also records which poses can be *entered by a
     rotation*, i.e. which trigger the engine's T-spin detector.
  2. Each resulting board is scored with El-Tetris-style weights plus the
     mode-specific shaping (right-edge well for `tetris`, T-slot upkeep for
     `tspin`).
  3. Two-ply lookahead: the best few candidates are re-scored by the best
     reply the known next piece has on the board they leave behind.
  4. The hold piece is searched the same way and swapped in when better.

Boards are evaluated as per-row bitmasks (bit x = column x filled) with
lookup tables for transitions / popcount / T-slot shapes — the search runs
inside the UI frame loop, so a plan has to cost a few milliseconds at most.

The emitted action queue is consumed one action per tick by the engine, which
gives pieces a visible slide/rotate animation instead of teleporting.
"""
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from ..core.game import Game
from ..core.pieces import BOARD_W, SHAPES, SPAWN_COL, SPAWN_ROW, TOTAL_H, get_kicks

# Weight profiles shape how the AI plays. Swap between them via the
# `mode` argument on `plan()`.


@dataclass(frozen=True)
class Weights:
    landing: float
    rows: float
    row_trans: float
    col_trans: float
    holes: float
    wells: float
    # row_exp > 1 makes multi-line clears disproportionately more valuable
    # than singles (encourages tetrises over trickle clears).
    row_exp: float = 1.0
    # When > 0 the AI earns a bonus for every row of "depth" the rightmost
    # column is kept below the minimum of the other nine — i.e., it protects
    # a tetris well on the right edge.
    right_well_bonus: float = 0.0
    # Multiplier applied to the T-spin score table when a placement triggers
    # the engine's T-spin detector. 0 in non-tspin modes.
    tspin_bonus: float = 0.0
    # Bonus per detectable T-slot left open on the resulting board. Encourages
    # the AI to preserve / build T-spin pockets between T pieces.
    tslot_preserve: float = 0.0


# Original El-Tetris (Dellacherie + improvements). Steady, mostly singles.
WEIGHTS_CALM = Weights(
    landing=-4.500158825082766,
    rows=3.4181268101392694,
    row_trans=-3.2178882868487753,
    col_trans=-9.348695305445199,
    holes=-7.899265427351652,
    wells=-3.3855972247263626,
)

# Tetris-chaser: exponential reward for bigger clears + right-edge well.
# wells penalty applies to columns 0-8 only (see _score) — the right-edge
# well is the one well we *want*, but a second well in the middle is junk.
WEIGHTS_TETRIS = Weights(
    landing=-2.5,
    rows=1.5,             # tetris = 1.5×4³ = 96 — must clearly beat the ~45
                          # right-well bonus forfeited by cashing in the well
    row_trans=-3.0,
    col_trans=-9.0,
    holes=-9.5,
    wells=-2.0,
    row_exp=3.0,
    right_well_bonus=9.0, # strongly reward depth on the rightmost column
)

# Depth past this earns no extra right-well shaping bonus: a tetris only needs
# 4 rows, and each extra well row already costs 2 row-transitions to maintain.
RIGHT_WELL_CAP = 5


# T-spin seeker: actively scores T-spin entries via SRS-kick rotation into
# 3-corner pockets, and rewards leaving open T-slots on the stack so future
# Ts have somewhere to land. Hole tolerance kept moderate so the AI doesn't
# bury the slots it just built.
WEIGHTS_TSPIN = Weights(
    landing=-3.0,
    rows=2.5,
    row_trans=-3.0,
    col_trans=-9.0,
    holes=-7.0,
    wells=-2.5,
    row_exp=1.0,
    tspin_bonus=5.0,
    tslot_preserve=30.0,
)

# Penalty applied when a T piece is placed without performing a T-spin —
# Cold Clear uses -152, but at our smaller score scale 60 is enough to make
# hold-swap dominate when an alternative exists.
WASTED_T_PENALTY = 60.0

MODES = {
    'calm': WEIGHTS_CALM,
    'tetris': WEIGHTS_TETRIS,
    'tspin': WEIGHTS_TSPIN,
}

# T-spin score table. Indexed by (kind, lines_cleared). The line-clearing rows
# track the engine's actual scoring table (core/scoring.py ÷ 10) so the
# planner's preferences match what the game pays out; the AI weights them via
# tspin_bonus.
#
# The 0-line rows are deliberately set to 0 even though the engine pays 400 /
# 100 for them: a T-spin that clears nothing burns the T — our highest-value
# scoring piece — for a one-off payout and forfeits the line-clearing double
# (1200 + B2B) that the same slot would have paid had we waited for the rows to
# fill. _evaluate() goes further and treats a 0-line spin exactly like any
# other wasted T.
TSPIN_SCORE_TABLE = {
    ('mini', 0): 0,     # worthless and it burns the T — never seek this
    ('mini', 1): 20,
    ('mini', 2): 40,
    ('full', 0): 0,     # T-spin zero: a premature spin — wait for the rows
    ('full', 1): 80,
    ('full', 2): 120,   # T-spin double — the bread-and-butter
    ('full', 3): 160,   # TST
}

# SRS kicks whose y-offset is ±2 promote a mini T-spin to full (TST kick).
TST_KICKS = {(-1, -2), (1, -2), (-1, 2), (1, 2)}


# ---------------------------------------------------------------------------
# Bitboard tables
# ---------------------------------------------------------------------------
W = BOARD_W
H = TOTAL_H
FULL = (1 << W) - 1
_VISIBLE_TOP = H - 20  # first visible row; rows above are the spawn buffer
_LAST_BIT = 1 << (W - 1)

_POP = [bin(i).count('1') for i in range(1 << W)]
_BITS = [tuple(x for x in range(W) if (i >> x) & 1) for i in range(1 << W)]


def _row_transitions_of(r: int) -> int:
    prev = 1  # left wall = filled
    t = 0
    for x in range(W):
        cur = (r >> x) & 1
        if cur != prev:
            t += 1
        prev = cur
    if not prev:
        t += 1  # right wall
    return t


_ROW_TRANS = [_row_transitions_of(i) for i in range(1 << W)]
# Variant that counts the last column as always filled. In tetris mode the
# open right well would otherwise cost 2 transitions per row, which silently
# *rewards* dumping blocks into the well (-3 × 2 = +6 per cell dumped) — more
# than the well bonus can counter.
_ROW_TRANS_WELL = [_ROW_TRANS[i | _LAST_BIT] for i in range(1 << W)]

# Piece tables. _PLACED[kind][rot][x + _XOFF] is the piece's row masks at
# column x — a tuple of (dy, mask) — or None when x puts it through a wall.
_XOFF = 2
_NX = W + _XOFF
_PLACED = {}
_MAX_DY = {}
# (min_dx, max_dx, ((dx, lowest dy in that column), ...)) for straight drops.
_PROFILE = {}
_KICKS = {}
# Rotations that produce distinct cell sets when sweeping every column.
_DISTINCT_ROTS = {'I': (0, 1), 'O': (0,), 'S': (0, 1), 'Z': (0, 1),
                  'T': (0, 1, 2, 3), 'J': (0, 1, 2, 3), 'L': (0, 1, 2, 3)}


def _build_tables() -> None:
    for kind, rots in SHAPES.items():
        _PLACED[kind] = []
        _MAX_DY[kind] = []
        _PROFILE[kind] = []
        for minos in rots:
            min_dx = min(dx for dx, _ in minos)
            max_dx = max(dx for dx, _ in minos)
            per_x = []
            for x in range(-_XOFF, W):
                if x + min_dx < 0 or x + max_dx >= W:
                    per_x.append(None)
                    continue
                by_dy = {}
                for dx, dy in minos:
                    by_dy[dy] = by_dy.get(dy, 0) | (1 << (x + dx))
                per_x.append(tuple(sorted(by_dy.items())))
            _PLACED[kind].append(per_x)
            _MAX_DY[kind].append(max(dy for _, dy in minos))
            bottoms = {}
            for dx, dy in minos:
                bottoms[dx] = max(bottoms.get(dx, -1), dy)
            _PROFILE[kind].append((min_dx, max_dx, tuple(sorted(bottoms.items()))))
        _KICKS[kind] = {}
        if kind != 'O':
            for fr in range(4):
                for d in (1, -1):
                    to = (fr + d) % 4
                    _KICKS[kind][(fr, to)] = tuple(get_kicks(kind, fr, to))


_build_tables()

# A mini-shaped slot is worth keeping, but far less than a full-shaped one
# (mini single pays 200 in-game vs 1200 for a T-spin double).
MINI_SLOT_WEIGHT = 0.35

_FRONT_SETS = {0: (0, 1), 1: (1, 3), 2: (2, 3), 3: (0, 2)}


def _build_slot_table() -> List[float]:
    """Slot value for every 3×3 neighbourhood (9 bits: top row in bits 0-2,
    middle 3-5, bottom 6-8; within a row bit 0 is the left cell). A slot is a
    spot where a T centered on the middle cell fits in some rotation AND 3 of
    the 4 corners are filled; 'full' when both front corners are filled (the
    engine's detector rule). Reachability is not checked — this is the
    structural signal used to reward leaving pockets open."""
    t_cells = [
        [(dx - 1, dy - 1) for dx, dy in SHAPES['T'][rot]] for rot in range(4)
    ]
    table = []
    for bits in range(512):
        def filled(ox: int, oy: int) -> bool:
            return bool((bits >> ((oy + 1) * 3 + (ox + 1))) & 1)
        corners = [filled(-1, -1), filled(1, -1), filled(-1, 1), filled(1, 1)]
        best = 0.0
        if sum(corners) >= 3:
            for rot in range(4):
                if any(filled(ox, oy) for ox, oy in t_cells[rot]):
                    continue
                fa, fb = _FRONT_SETS[rot]
                if corners[fa] and corners[fb]:
                    best = 1.0
                    break
                best = MINI_SLOT_WEIGHT
        table.append(best)
    return table


_SLOT_TABLE = _build_slot_table()


def _to_rows(grid) -> List[int]:
    rows = []
    for row in grid:
        r = 0
        for x, c in enumerate(row):
            if c is not None:
                r |= 1 << x
        rows.append(r)
    return rows


def _fits(rows, placed, y: int) -> bool:
    """placed: an entry of _PLACED (None = through a wall). Cells above the
    board count as free, the floor as solid — same as Board.is_free."""
    if placed is None:
        return False
    for dy, m in placed:
        yy = y + dy
        if yy >= H:
            return False
        if yy >= 0 and rows[yy] & m:
            return False
    return True


def _cell_filled(rows, x: int, y: int) -> bool:
    """Walls / floor count as filled (matches Board.is_free semantics)."""
    if x < 0 or x >= W or y >= H:
        return True
    if y < 0:
        return False
    return bool((rows[y] >> x) & 1)


def _detect_t_spin_pose(rows, rot: int, x: int, y: int, last_kick: Tuple[int, int]) -> str:
    """Returns '', 'mini', or 'full' — replicates Game._detect_t_spin for an
    arbitrary pose (so the planner can score un-locked candidates)."""
    cx, cy = x + 1, y + 1
    filled = (
        _cell_filled(rows, cx - 1, cy - 1), _cell_filled(rows, cx + 1, cy - 1),
        _cell_filled(rows, cx - 1, cy + 1), _cell_filled(rows, cx + 1, cy + 1),
    )
    if sum(filled) < 3:
        return ''
    fa, fb = _FRONT_SETS[rot]
    if filled[fa] and filled[fb]:
        return 'full'
    if last_kick in TST_KICKS:
        return 'full'
    return 'mini'


def _stack_top(rows) -> int:
    """Index of the highest non-empty row (H when the board is empty)."""
    for y in range(H):
        if rows[y]:
            return y
    return H


def _count_t_slots(rows, top: int) -> float:
    """Weighted slot count: full-shaped slots count 1.0, mini-shaped 0.35.
    Capped so a deeply pocked stack doesn't dominate the score. Only a window
    around the stack top is scanned — slots can't form in the empty region
    above, and ones buried far below aren't reachable anyway."""
    if top >= H - 1:
        return 0.0
    total = 0.0
    table = _SLOT_TABLE
    for cy in range(max(1, top - 1), min(H - 1, top + 5)):
        a = rows[cy - 1]
        b = rows[cy]
        c = rows[cy + 1]
        if b == FULL:
            continue
        for s in range(W - 2):
            total += table[((a >> s) & 7) | (((b >> s) & 7) << 3) | (((c >> s) & 7) << 6)]
    return min(total, 3.0)


def _column_heights(rows, top: int) -> List[int]:
    heights = [0] * W
    seen = 0
    for y in range(top, H):
        new = rows[y] & ~seen
        if new:
            for x in _BITS[new]:
                heights[x] = H - y
            seen |= new
            if seen == FULL:
                break
    return heights


def _board_value(rows, top: int, w: Weights) -> float:
    """Static evaluation of a board: transitions, holes, wells, and in tetris
    mode the right-well shaping terms."""
    tetris_mode = w.right_well_bonus > 0
    rt = _ROW_TRANS_WELL if tetris_mode else _ROW_TRANS
    pop = _POP
    rowt = 2 * top  # every empty row costs its two wall transitions
    colt = 0
    holes = 0
    heights = [0] * W
    seen = 0
    prev = 0
    for y in range(top, H):
        r = rows[y]
        rowt += rt[r]
        colt += pop[prev ^ r]
        prev = r
        new = r & ~seen
        if new:
            for x in _BITS[new]:
                heights[x] = H - y
            seen |= new
        holes += pop[seen & ~r]
    colt += pop[FULL ^ prev]  # floor is solid

    # Wells: columns lower than both neighbours, triangular in depth. In
    # tetris mode the right-edge well is intentional, so only the *unwanted*
    # wells (columns 0-8) are punished.
    wells = 0
    last = W - 1
    for x in range(W - 1 if tetris_mode else W):
        hx = heights[x]
        left = heights[x - 1] if x > 0 else hx
        right = heights[x + 1] if x < last else hx
        depth = (left if left < right else right) - hx
        if depth > 0:
            wells += depth * (depth + 1) // 2

    score = (
        w.row_trans * rowt
        + w.col_trans * colt
        + w.holes * holes
        + w.wells * wells
    )
    if tetris_mode:
        # Rows the banked I would clear right now: counted upward from the
        # top of the well column's stack, consecutive rows with columns 0-8
        # filled and the well cell empty. This — not min-column depth — is
        # the actual tetris payout condition, so it earns the full rate.
        well_h = heights[last]
        y = H - 1 - well_h
        ready = 0
        almost_full = FULL ^ _LAST_BIT
        while y >= 0 and ready < 4 and rows[y] == almost_full:
            ready += 1
            y -= 1
        score += w.right_well_bonus * ready
        # Smaller shaping term on raw well depth so progress counts even
        # before a row completes.
        depth = min(heights[:last]) - well_h
        if depth > 0:
            score += 0.4 * w.right_well_bonus * min(depth, RIGHT_WELL_CAP)
        # Blocks dumped into the well column poison future tetrises until
        # they're dug back out — charge for each one directly.
        score -= 0.6 * w.right_well_bonus * well_h
    return score


def _place(rows, placed, y: int) -> Tuple[List[int], int]:
    """Lock a piece and clear lines. Returns (new rows, lines cleared)."""
    new = rows[:]
    full = False
    for dy, m in placed:
        yy = y + dy
        if yy >= 0:
            v = new[yy] | m
            new[yy] = v
            if v == FULL:
                full = True
    if not full:
        return new, 0
    kept = [r for r in new if r != FULL]
    cleared = H - len(kept)
    return [0] * cleared + kept, cleared


def _t_proximity_factor(game: Game) -> float:
    """How close is the next T? Used to scale slot-preservation rewards.
    Floor at 0.4 because the 7-bag randomizer guarantees a T within 7 pieces —
    setting it lower made the AI flatten slots assuming T would never come."""
    if game.hold == 'T':
        return 1.0
    upcoming = game.bag.peek(7)
    for i, kind in enumerate(upcoming):
        if kind == 'T':
            return max(0.4, 1.0 - 0.12 * i)
    return 0.4


def _danger_factor(top: int) -> float:
    """1.0 when stack is safe, decays toward 0 when the stack is dangerously
    high. Used to suppress slot-preservation and wasted-T penalties so the AI
    will sacrifice setups for survival when it's about to top out."""
    headroom = top - _VISIBLE_TOP  # empty visible rows above the stack
    if headroom >= 10:
        return 1.0
    if headroom >= 5:
        return (headroom - 4) / 6.0  # smooth ramp 1.0 → 0.17
    return 0.0  # panic — stack > 15 rows tall, ignore setups, just clear


# ---------------------------------------------------------------------------
# Move generation
# ---------------------------------------------------------------------------
# Cap on actions taken after the piece first touches down. Every successful
# grounded move resets the engine's lock timer, but only LOCK_MOVE_RESETS (15)
# times — staying well under that keeps tuck/spin paths from locking early.
MAX_GROUND_ACTIONS = 8

_SPIN_RANK = {'': 0, 'mini': 1, 'full': 2}


@dataclass
class _Move:
    rot: int
    x: int
    y: int
    spin: str            # '', 'mini', 'full' — what the engine will detect
    actions: List[str]


def _trace(parents, state) -> List[str]:
    acts: List[str] = []
    link = parents[state]
    while link is not None:
        state, act = link
        acts.append(act)
        link = parents[state]
    acts.reverse()
    return acts


def _generate_moves(rows, kind: str, sx: int, sy: int, srot: int) -> List[_Move]:
    """Every resting pose reachable from (sx, sy, srot), with its action path.

    Search states are (phase, x, y, rot). Phase 0 is the piece manoeuvring in
    the air at spawn height; a 'soft_drop' (drop until grounded — the app
    executes it in a single tick) moves it to phase 1, where it shuffles
    along the stack. A phase-1 piece that slides off a ledge must drop again
    before doing anything else, so real gravity can never desync the path.
    """
    placed_k = _PLACED[kind]
    kicks_k = _KICKS[kind]
    is_t = kind == 'T'
    start = (0, sx, sy, srot)
    parents = {start: None}
    ground_depth = {}
    finals = {}   # (x, y, rot) -> first state that rests there
    spins = {}    # (x, y, rot) -> (rank, source state, action, kind)
    queue = [start]

    def expand(s, depth: int) -> None:
        """Enqueue the left / right / cw / ccw successors of state s."""
        ph, x, y, rot = s
        for dx, act in ((-1, 'left'), (1, 'right')):
            nx = x + dx
            idx = nx + _XOFF
            if 0 <= idx < _NX and _fits(rows, placed_k[rot][idx], y):
                ns = (ph, nx, y, rot)
                if ns not in parents:
                    parents[ns] = (s, act)
                    ground_depth[ns] = depth
                    queue.append(ns)
        if not kicks_k:
            return  # O doesn't rotate
        for dr, act in ((1, 'cw'), (-1, 'ccw')):
            nrot = (rot + dr) % 4
            for kick in kicks_k[(rot, nrot)]:
                nx = x + kick[0]
                ny = y + kick[1]
                idx = nx + _XOFF
                if not (0 <= idx < _NX):
                    continue
                npl = placed_k[nrot][idx]
                if not _fits(rows, npl, ny):
                    continue
                # The engine takes the first kick that fits.
                ns = (ph, nx, ny, nrot)
                if ns not in parents:
                    parents[ns] = (s, act)
                    ground_depth[ns] = depth
                    queue.append(ns)
                if is_t and ph == 1 and not _fits(rows, npl, ny + 1):
                    # Rotated straight into a resting pose: the rotation is
                    # the last action at lock time, so the engine's T-spin
                    # detector sees it.
                    sk = _detect_t_spin_pose(rows, nrot, nx, ny, kick)
                    if sk:
                        pose = (nx, ny, nrot)
                        prev = spins.get(pose)
                        if prev is None or _SPIN_RANK[sk] > prev[0]:
                            spins[pose] = (_SPIN_RANK[sk], s, act, sk)
                break

    # Air phase first, to exhaustion — so a placement reachable by a plain
    # drop always gets that path rather than a slide along the stack.
    qi = 0
    while qi < len(queue):
        expand(queue[qi], 0)
        qi += 1
    for s in list(queue):
        _ph, x, y, rot = s
        pl = placed_k[rot][x + _XOFF]
        while _fits(rows, pl, y + 1):
            y += 1
        ns = (1, x, y, rot)
        if ns not in parents:
            parents[ns] = (s, 'soft_drop')
            ground_depth[ns] = 0
            queue.append(ns)

    # Ground phase.
    while qi < len(queue):
        s = queue[qi]
        qi += 1
        _ph, x, y, rot = s
        pl = placed_k[rot][x + _XOFF]
        depth = ground_depth[s]
        if _fits(rows, pl, y + 1):
            # Slid off a ledge: fall before anything else.
            y += 1
            while _fits(rows, pl, y + 1):
                y += 1
            ns = (1, x, y, rot)
            if ns not in parents:
                parents[ns] = (s, 'soft_drop')
                ground_depth[ns] = depth + 1
                queue.append(ns)
            continue
        if (x, y, rot) not in finals:
            finals[(x, y, rot)] = s
        if depth < MAX_GROUND_ACTIONS:
            expand(s, depth + 1)

    moves: List[_Move] = []
    seen_cells = set()
    max_dy_k = _MAX_DY[kind]
    for pose, state in finals.items():
        x, y, rot = pose
        if y + max_dy_k[rot] < _VISIBLE_TOP:
            continue  # would lock entirely inside the buffer = top-out
        spin = spins.get(pose)
        if spin is not None and spin[3] == 'mini' and not _place(
                rows, placed_k[rot][x + _XOFF], y)[1]:
            # A mini that clears nothing is a technicality — a T nudged
            # against a wall with a last-second rotation. Don't go out of
            # the way to enter by rotation just to trigger it.
            spin = None
        if spin is not None:
            _rank, src, act, sk = spin
            actions = _trace(parents, src)
            actions.append(act)
            moves.append(_Move(rot, x, y, sk, actions))
            continue
        if not is_t:
            # Symmetric pieces reach the same cells in two rotations; the
            # first one found has the shorter path.
            cells = tuple((y + dy, m) for dy, m in placed_k[rot][x + _XOFF])
            if cells in seen_cells:
                continue
            seen_cells.add(cells)
        actions = _trace(parents, state)
        # Let gravity carry out the final fall instead of snapping down, so
        # ordinary placements keep their visible descent.
        if actions and actions[-1] == 'soft_drop':
            actions.pop()
        moves.append(_Move(rot, x, y, '', actions))
    return moves


def _straight_drops(rows, kind: str, heights):
    """(rot, x, y) for every straight-down landing. Cheap move generator for
    the lookahead ply, where tucks rarely change the verdict."""
    for rot in _DISTINCT_ROTS[kind]:
        min_dx, max_dx, bottoms = _PROFILE[kind][rot]
        max_dy = _MAX_DY[kind][rot]
        for x in range(-min_dx, W - max_dx):
            y = H
            for dx, bdy in bottoms:
                cy = H - heights[x + dx] - 1 - bdy
                if cy < y:
                    y = cy
            if y + max_dy < _VISIBLE_TOP:
                continue
            yield rot, x, y


def _simple_spins(rows, heights):
    """(rot, x, y, kind) for T-spins entered by one rotation after a straight
    drop — the common entry, and cheap enough for the lookahead ply."""
    placed_t = _PLACED['T']
    kicks_t = _KICKS['T']
    for approach_rot in range(4):
        min_dx, max_dx, bottoms = _PROFILE['T'][approach_rot]
        for ax in range(-min_dx, W - max_dx):
            y = H
            for dx, bdy in bottoms:
                cy = H - heights[ax + dx] - 1 - bdy
                if cy < y:
                    y = cy
            for dr in (1, -1):
                rot = (approach_rot + dr) % 4
                for kick in kicks_t[(approach_rot, rot)]:
                    fx = ax + kick[0]
                    fy = y + kick[1]
                    idx = fx + _XOFF
                    if not (0 <= idx < _NX):
                        continue
                    pl = placed_t[rot][idx]
                    if not _fits(rows, pl, fy):
                        continue
                    if not _fits(rows, pl, fy + 1):
                        sk = _detect_t_spin_pose(rows, rot, fx, fy, kick)
                        if sk and fy + _MAX_DY['T'][rot] >= _VISIBLE_TOP:
                            yield rot, fx, fy, sk
                    break


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
# Building-signal value (in TSPIN_SCORE_TABLE units) for a *reachable* full
# T-spin pose that clears 0 lines right now. The fire path scores this at 0 —
# we never want to spin a slot open before its rows fill — but in the lookahead
# context a reachable full slot means "a T-spin double is one row-fill away," so
# we reward non-T pieces for building toward it. Without this the planner stops
# constructing full setups and drifts to easy mini-singles.
LOOKAHEAD_FULL_SLOT_VALUE = 40


# Value lost per empty cell in the two rows a T-spin-double pose would clear.
SETUP_MISSING_COST = 12
# Weight of the future-T projection, and the T-proximity factor below which
# it isn't worth computing.
LOOKAHEAD_WEIGHT = 0.5
LOOKAHEAD_MIN_T = 0.55


def _best_lookahead_t_bonus(rows, top: int, w: Weights) -> float:
    """Best T-spin bonus a future T could collect on this board.

    A fireable double is worth the full table value. A full-shaped slot whose
    two rows aren't complete yet is worth that minus a charge per missing
    cell — a smooth gradient that pays the other pieces for *finishing* the
    rows around a slot instead of for merely leaving a pocket open."""
    best = 0
    heights = _column_heights(rows, top)
    placed_t = _PLACED['T']
    pop = _POP
    for rot, x, y, sk in _simple_spins(rows, heights):
        _new, cleared = _place(rows, placed_t[rot][x + _XOFF], y)
        pts = TSPIN_SCORE_TABLE.get((sk, cleared), 0)
        if sk == 'full':
            if rot == 2 and cleared < 2:
                # Pointing-down pose: the T fills rows y+1 and y+2.
                missing = (W - 3 - pop[rows[y + 1]]) + (W - 1 - pop[rows[y + 2]])
                graded = TSPIN_SCORE_TABLE[('full', 2)] - SETUP_MISSING_COST * missing
                pts = max(graded, LOOKAHEAD_FULL_SLOT_VALUE // 2)
            elif pts == 0:
                # A fireable full slot waiting on its rows — reward the setup
                # even though firing it now would clear nothing.
                pts = LOOKAHEAD_FULL_SLOT_VALUE
        if pts > best:
            best = pts
    return w.tspin_bonus * best


def _evaluate(
    rows,
    kind: str,
    rot: int,
    x: int,
    y: int,
    spin: str,
    w: Weights,
    t_factor: float,
    slots_before: float,
    lookahead: bool,
) -> Tuple[float, float, int, List[int]]:
    """Score locking `kind` at (rot, x, y). Returns (score, move_part,
    cleared, rows after). `move_part` is the share of the score that belongs
    to the move itself (landing height, clears, T-spin payout, T shaping) as
    opposed to the board it leaves — the two-ply search keeps the former and
    replaces the latter with the best follow-up."""
    new, cleared = _place(rows, _PLACED[kind][rot][x + _XOFF], y)
    top = _stack_top(new)
    board = _board_value(new, top, w)
    move = w.landing * (H - (y + _MAX_DY[kind][rot]))
    if cleared:
        move += w.rows * (cleared ** w.row_exp)
    if w.tspin_bonus > 0:
        slots = _count_t_slots(new, top) if w.tslot_preserve > 0 else 0.0
        # t_factor scales slot rewards by how close a T is — preserving slots
        # when T is 6 pieces away just towers the stack and ends the run.
        board += w.tslot_preserve * t_factor * slots
        if kind == 'T':
            if spin and cleared:
                move += w.tspin_bonus * TSPIN_SCORE_TABLE.get((spin, cleared), 0)
            elif not cleared:
                # Wasted-T penalty: a T placed as filler is a missed T-spin
                # opportunity. The hold logic in plan() should usually catch
                # this, but when hold is already used or the held piece is
                # also T we end up here. Make plopping the T expensive so any
                # non-trivial alternative is preferred.
                move -= WASTED_T_PENALTY
                if slots < slots_before:
                    # ...and doubly so when it plugs the slot it was meant
                    # to spin into.
                    move -= (slots_before - slots) * w.tslot_preserve * 1.5
        else:
            # Slot-destruction penalty.
            if slots < slots_before:
                move -= (slots_before - slots) * w.tslot_preserve * 1.5 * t_factor
            # The projection is the most expensive scoring branch — only run
            # it when a T is close enough to pay off and a slot exists at all.
            if lookahead and t_factor >= LOOKAHEAD_MIN_T and slots > 0.0:
                move += LOOKAHEAD_WEIGHT * t_factor * _best_lookahead_t_bonus(new, top, w)
    return board + move, move, cleared, new


def _best_reply(rows, kind: str, w: Weights, t_factor: float) -> float:
    """Best single-ply score `kind` can reach on `rows` (straight drops, plus
    one-rotation T-spin entries in tspin mode)."""
    top = _stack_top(rows)
    heights = _column_heights(rows, top)
    tspin_mode = w.tspin_bonus > 0
    slots_before = _count_t_slots(rows, top) if tspin_mode else 0.0
    best = None
    for rot, x, y in _straight_drops(rows, kind, heights):
        score = _evaluate(rows, kind, rot, x, y, '', w, t_factor, slots_before, False)[0]
        if best is None or score > best:
            best = score
    if tspin_mode and kind == 'T':
        for rot, x, y, sk in _simple_spins(rows, heights):
            score = _evaluate(rows, kind, rot, x, y, sk, w, t_factor, slots_before, False)[0]
            if best is None or score > best:
                best = score
    # No legal landing = the reply tops out.
    return best if best is not None else -1e6


@dataclass
class Plan:
    rot: int
    x: int
    use_hold: bool
    score: float
    # Lines the simulated placement cleared.
    cleared: int = 0
    # True when the placement is entered by a rotation the engine will score
    # as a T-spin; tspin_kind is 'mini' or 'full'.
    is_tspin: bool = False
    tspin_kind: str = ''
    # Exact engine actions that carry the piece to the placement.
    actions: List[str] = field(default_factory=list)
    # Board (row bitmasks) the planner expects once this piece locks — lets
    # tests verify that execution matched the plan.
    expected_rows: Optional[List[int]] = None


# How many of the best first-ply candidates get a second-ply look.
BEAM_WIDTH = 6


def _best_placement(
    rows,
    kind: str,
    w: Weights,
    t_factor: float,
    start: Tuple[int, int, int],
    next_kind: Optional[str],
) -> Optional[Plan]:
    """Best placement for `kind` starting from pose `start` = (x, y, rot)."""
    moves = _generate_moves(rows, kind, start[0], start[1], start[2])
    if not moves:
        return None
    tspin_mode = w.tspin_bonus > 0
    slots_before = _count_t_slots(rows, _stack_top(rows)) if tspin_mode else 0.0
    cands = []
    for mv in moves:
        score, move_part, cleared, new = _evaluate(
            rows, kind, mv.rot, mv.x, mv.y, mv.spin, w, t_factor, slots_before, True
        )
        cands.append((score, move_part, cleared, new, mv))

    if next_kind is None or BEAM_WIDTH <= 0:
        score, _mp, cleared, new, mv = max(cands, key=lambda c: c[0])
    else:
        cands.sort(key=lambda c: c[0], reverse=True)
        best = None
        best_total = 0.0
        for cand in cands[:BEAM_WIDTH]:
            total = cand[1] + _best_reply(cand[3], next_kind, w, t_factor)
            if best is None or total > best_total:
                best = cand
                best_total = total
        _s, _mp, cleared, new, mv = best
        score = best_total
    return Plan(
        rot=mv.rot,
        x=mv.x,
        use_hold=False,
        score=score,
        cleared=cleared,
        is_tspin=bool(mv.spin),
        tspin_kind=mv.spin,
        actions=mv.actions,
        expected_rows=new,
    )


# A T is only spent on purpose for a spin at least this good; anything less
# (a mini, a full single) is taken only when the T can't be kept in reserve.
FIRE_MIN_LINES = 2


def _has_worthwhile_tspin(rows, start: Tuple[int, int, int]) -> bool:
    """Can a T (starting at `start`) fire a full T-spin that clears at least
    FIRE_MIN_LINES lines?"""
    placed_t = _PLACED['T']
    for mv in _generate_moves(rows, 'T', start[0], start[1], start[2]):
        if mv.spin == 'full' and (
            _place(rows, placed_t[mv.rot][mv.x + _XOFF], mv.y)[1] >= FIRE_MIN_LINES
        ):
            return True
    return False


# Below this danger level the AI abandons setup play entirely and falls back
# to pure-survival weights. Corresponds to a stack ≥ ~14 rows tall.
PANIC_DANGER = 0.35

_SPAWN = (SPAWN_COL, SPAWN_ROW, 0)


def plan(game: Game, mode: str = 'calm') -> Optional[Plan]:
    if game.piece is None:
        return None
    w = MODES.get(mode, WEIGHTS_CALM)
    rows = _to_rows(game.board.grid)

    danger = _danger_factor(_stack_top(rows))
    if danger <= PANIC_DANGER and (w.tspin_bonus > 0 or w.right_well_bonus > 0):
        # Panic: stack is near the ceiling. Drop all setup play — well
        # discipline, slot preservation, wasted-T penalties — and dig with
        # survival weights until there's headroom again.
        w = WEIGHTS_CALM

    if w.tspin_bonus > 0:
        # Multiplied factor: T proximity × stack-danger gating. When stack is
        # high, slot-preservation rewards collapse to keep the AI alive.
        t_factor = _t_proximity_factor(game) * danger
    else:
        t_factor = 0.0

    cur_kind = game.piece.kind
    cur_start = (game.piece.x, game.piece.y, game.piece.rot)
    upcoming = game.bag.peek(2)
    # Piece that follows the placement, with and without a hold swap. Swapping
    # into an empty hold pulls the next queue piece into play.
    next_plain = upcoming[0]
    if game.hold is not None:
        hold_kind = game.hold
        next_after_hold = upcoming[0]
    else:
        hold_kind = upcoming[0]
        next_after_hold = upcoming[1]

    def best_current(tf: float = t_factor) -> Optional[Plan]:
        return _best_placement(rows, cur_kind, w, tf, cur_start, next_plain)

    def best_held(tf: float = t_factor) -> Optional[Plan]:
        p = _best_placement(rows, hold_kind, w, tf, _SPAWN, next_after_hold)
        if p is not None:
            p.use_hold = True
        return p

    # Tspin mode: when the *current* piece is T and it can't fire a real
    # T-spin double right now, bank it in hold instead of spending it. A spin
    # that clears nothing — or only a mini / single — burns the T, and usually
    # the slot with it, for a fraction of what the same slot pays once its
    # rows are full. With a T already banked there's nowhere to put a second
    # one, so that case falls through to the generic search, where a T that
    # clears nothing is charged WASTED_T_PENALTY whether it spun in or not.
    if (
        w.tspin_bonus > 0
        and cur_kind == 'T'
        and not game.hold_used
        and game.hold != 'T'
        and not _has_worthwhile_tspin(rows, cur_start)
    ):
        # After the swap the T sits in reserve → t_factor = 1.0 × danger.
        alt = best_held(danger)
        if alt is not None:
            return alt

    # Tetris mode: manage the I piece around the right-edge well. The test
    # for both banking and firing is the same: can an I clear 4 lines on this
    # board right now?
    cur: Optional[Plan] = None
    if w.right_well_bonus > 0 and not game.hold_used:
        if cur_kind == 'I' and game.hold != 'I':
            # Bank the I unless it can pay out a tetris immediately —
            # otherwise the eval happily spends it as flat filler and the
            # well starves.
            cur = best_current()
            if cur is None or cur.cleared < 4:
                alt = best_held()
                if alt is not None:
                    return alt
            # else: fall through — the generic compare below keeps the tetris.
        elif game.hold == 'I' and cur_kind != 'I':
            # Fire the banked I as soon as it can clear a tetris. Without
            # this the generic hold compare below (with its anti-waste
            # margin) keeps the I locked up while the well sits ready.
            alt = best_held()
            if alt is not None and alt.cleared >= 4:
                return alt

    if cur is None:
        cur = best_current()

    if not game.hold_used:
        alt = best_held()
        # A banked I is for the tetris — only release it for a 4-line clear
        # (or under a much larger margin, e.g. the stack badly needs an I).
        margin = 5.0
        if w.right_well_bonus > 0 and hold_kind == 'I' and (alt is None or alt.cleared < 4):
            margin = 60.0
        if alt is not None and (cur is None or alt.score > cur.score + margin):
            return alt
    return cur


def plan_to_actions(game: Game, plan_: Plan) -> List[str]:
    """Action queue for a plan. A hold plan is just the swap — the caller
    re-plans for the piece that comes into play."""
    if plan_.use_hold:
        return ['hold']
    return list(plan_.actions)
