<p align="center"><b>English</b> · <a href="README.ko.md">한국어</a></p>

# Petris

A little tetris that soothes a heart worn down by vibe coding.

It plays itself in the corner of your screen. Typing speeds up the blocks and scores points. Daily totals go into a diary.

<p align="center"><img src="screenshot.png" width="200" alt="Petris running in the corner of the screen"></p>

Want a turn? Hit ▶ in the hover sidebar (or *manual play* in the tray menu) and play it yourself: ←/→ move, ↓ soft drop, ↑ or X rotate, Z rotate back, Space hard drop, C hold, Esc hands it back. Clicking away also hands it back.

Windows only.

## Install

Grab `Petris.exe` from the [latest release](../../releases) and double-click. If SmartScreen warns, click "More info" → "Run anyway".

## Build

```
py -m pip install -r requirements.txt
py -m PyInstaller --clean --noconfirm Petris.spec
```

## License

MIT.
