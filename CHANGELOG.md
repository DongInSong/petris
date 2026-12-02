# Changelog

## 1.2.2 — 2026-12-02

- At 50% scale the sidebar's ↘ (snap bottom-right) button was missing:
  the ▶ manual-play button added in 1.2.0 took its slot in the 200px-tall
  sidebar. ▶ now sits below the four snap buttons, so all four corners
  show again at 50% (▶ stays in the tray menu there); larger scales are
  unchanged apart from ▶ moving down.

## 1.2.1 — 2026-11-30

- The AI no longer goes out of its way to end a T placement with a
  rotation just to register a mini T-spin that clears nothing (a T
  nudged against a wall), and a zero-line mini is no longer announced
  with a banner. Mini T-spins that clear a line are unchanged.

## 1.2.0 — 2026-11-30

- **Manual play.** Hit ▶ in the sidebar (or *manual play* in the tray
  menu) to take over from the AI: ←/→ move (with auto-repeat), ↓ soft
  drop, ↑ / X rotate, Z / Ctrl rotate back, Space hard drop, C / Shift
  hold, Esc back to auto.
  - Keys are read only while the Petris window has focus — typing in
    other apps is never captured. Clicking away (or 3 s without focus)
    hands the game back to the AI, which re-plans from wherever the
    piece is.
  - Hand play runs at its own pace: gravity starts at 700 ms/row and
    tightens every 10 lines; the typing multiplier is pinned at 1× so
    control keys don't inflate the score. Points still go to the diary.
  - Letter keys are matched by virtual-key code too, so they work with a
    Korean IME switched on.

## 1.1.0 — 2026-11-30

- Rewrite the AI search core. Measured over 10 games × 300 pieces (raw
  score per 100 pieces): **calm** 4,935 → 5,188, **tetris** 8,057 → 9,574
  (4-line clears 177 → 236), **tspin** 10,798 → 11,935. Zero top-outs, and every piece locks exactly where planned,
  at 1×–8× speed.
  - Move generation is now a breadth-first search over the engine's own
    actions (move / rotate with SRS kicks / soft drop), so the AI finds
    tucks under overhangs and kick-ins — not just straight drops — and
    always emits a path the engine can actually execute.
  - Two-ply lookahead: the best candidates are re-scored by the best
    reply of the known next piece.
  - Boards are evaluated as row bitmasks with lookup tables; a plan
    costs ~1–3 ms (was up to ~25 ms in tspin mode, inside the frame loop).
- tspin: stop spending the T on spins that clear nothing. A 0-line spin
  is now charged like any other wasted T (plus a penalty for plugging
  the slot), the T is banked unless it can fire a real T-spin double,
  and the other pieces are rewarded for completing the two rows around
  a slot rather than for merely leaving a pocket open. T pieces spent
  without clearing a line: ~6% → ~1.5%; T-spin doubles 69 → 89.
- Presentation pass — locks and clears now have weight:
  - Banners for anything better than a single (`DOUBLE`, `TRIPLE`,
    `QUAD`, `T-SPIN DOUBLE`, `ALL CLEAR`, …) with back-to-back and combo
    lines underneath, plus a `+points` popup rising from the cleared rows.
  - Cleared rows wipe outward in a flash before the particles fly; quads
    and T-spin doubles add a shockwave ring and a screen jolt.
  - Pieces flash as they lock. Hard-drop slams leave a light beam down
    each column, kick dust out sideways, and bump the board.
  - Speed lines stream up the well while the typing multiplier is ≥ 2.5×.
  - Top-outs flash and shake as the stack collapses.
- Two new themes: **ember** (coal-dark blocks that glow and breathe from
  within, rising cinders) and **mono** (flat ink greys with a single
  vermilion accent).
- Theme polish: ambient blocks are now soft rounded tiles with a thin
  outline (they no longer dissolve into light wallpapers); vivid and
  aurora get a glint that sweeps across the stack every few seconds;
  every floating theme gets faint side rails and a floor line.
- neon / ember: score, multiplier and banner text no longer smear. The
  glow is now a smooth halo stroked around the glyph outlines instead of
  stacked offset copies of the text.
- Blocks are drawn from a sprite cache, so despite the extra effects a
  frame paints faster than before (neon 3.0 → 1.7 ms avg).
- `scripts/theme_preview.py --effects` stages a T-spin double and a slam
  mid-animation for eyeballing banners, beams and rings.
- Diary: `sessions` counted every 30-second autosave as a new session;
  it now counts app launches (per day).
- `scripts/tspin_test.py` also reports planner time and whether each
  piece locked where the plan said it would.

## 1.0.4 — 2026-06-12

- Two new themes: **aurora** (frosted-glass blocks, drifting orb
  particles) and **retro** (Game Boy DMG: pea-green LCD panel,
  three-shade monochrome blocks).
- Visual overhaul of existing themes. Each theme now picks a block
  style (bevel / candy / neon / glass / lcd), ghost style (fill /
  outline), and particle style (square / confetti / spark / orb):
  - vivid: glossy rounded candy blocks with a deeper arcade palette,
    confetti bursts, hollow-outline ghost.
  - neon: rounded bloom instead of stacked rect halos, white tube core,
    velocity-aligned spark streaks.
- `scripts/theme_preview.py` renders every theme over dark and light
  backdrops to PNGs for eyeballing changes without launching the app.

## 1.0.3 — 2026-06-11

- Overhaul AI mode logic. Measured over 10 games × 300 pieces (raw
  score per 100 pieces): **tetris** 5,430 → 8,057 (+48%, 4-line clears
  19 → 177), **tspin** 7,672 → 10,785 (+41%, full T-spins 86 → 201);
  calm unchanged. Zero top-outs in all modes at 1×–6× speed.
  - tetris: fix a scoring distortion where row-transition penalties paid
    the AI +6 to dump blocks into the well; reward tetris-ready rows
    (cols 0–8 full, well empty) instead of min-column depth; bank the I
    piece in hold and fire it the moment a 4-line clear is available;
    penalize interior wells and well-column garbage.
  - tspin: hold the T through worthless mini T-spin zeros; weight
    full-shaped T-slots over mini-shaped ones when preserving setups;
    align the planner's T-spin score table with the engine's actual
    payouts; fix line-count simulation for kicked entries.
  - all modes: panic fallback to survival weights when the stack nears
    the ceiling.
- `scripts/tspin_test.py` now reports raw score and the 1/2/3/4-line
  clear distribution.

## 1.0.2 — 2026-05-08

- Add **Start with Windows** toggle to the tray menu. Registers a Task
  Scheduler logon trigger with `HighestAvailable` run level so an elevated
  launch survives reboots (the simpler HKCU Run key would lose elevation
  and break keystroke capture from UAC-elevated apps via UIPI). Toggling
  prompts UAC; querying state does not. Available only in the packaged
  exe — disabled with a tooltip in dev runs.

## 1.0.1 — 2026-04-26

- Fix popup menus (scale `%` right-click, tray) rendering invisible
  black-on-black text. The window and sidebar's `background: transparent`
  rules were unscoped and cascaded into descendant menu popups; both are
  now scoped to their owning widgets.
- Redesign the diary dialog: compact dark layout with summary cards
  (total / best day / play time / days), segmented sort toggle, podium
  colors for the top 3 in score view.
- Split the README into English (`README.md`) and Korean (`README.ko.md`)
  with a top-of-page language switcher.

## 1.0.0 — 2026-04-21

First public release.

- Auto-playing tetris engine: SRS rotation with wall kicks, 7-bag randomizer,
  hold piece, lock delay with reset cap, T-spin detection, B2B, combo.
- Heuristic AI (El-Tetris weights) that plans placements per piece.
- Global key hook (pynput) feeds a decay-based boost multiplier (1× idle to
  8× with sustain combo). Multiplier drives gravity, rotation/move tempo,
  lock delay, and score weight.
- Hard-drop "slam" above a configurable threshold, with a 500 ms cooldown.
- Frameless translucent window, always on top. Hover reveals a vertical
  sidebar with drag handle, corner snaps, scale, opacity, theme, diary,
  and quit.
- Daily diary aggregating score, lines, pieces, keystrokes, duration,
  active time, max combo, and max B2B. Multiple sessions on the same
  day accumulate.
- Settings (position, scale, opacity, theme, sidebar side) persist across
  runs. Data directory migrates from `tetris-hover` to `Petris`
  automatically.
- System tray icon with show/hide, theme, snap-to, diary, reset size,
  and quit.
- Windows 11 DWM border and rounded corners suppressed for a clean edge.
