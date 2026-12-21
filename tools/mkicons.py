"""Generate the Beamland icons (tray symbolic variants + app icon)."""
import sys
from pathlib import Path

out = Path(sys.argv[1])
C = "#2e3436"
SCREEN = (f'<path d="M5.4 10.25H1.75V1.75h12.5v8.5h-3.65" fill="none" stroke="{C}" '
          f'stroke-width="1.5" stroke-linejoin="round"/>')
PHONE = (f'<rect x="6.15" y="8.1" width="3.7" height="7.15" rx="0.7" fill="none" stroke="{C}" '
         f'stroke-width="1.2"/><circle cx="8" cy="13.85" r="0.55" fill="{C}"/>')
ARCS = (f'<path d="M5.45 5.25a3.6 3.6 0 0 1 5.1 0" fill="none" stroke="{C}" stroke-width="1.15" '
        f'stroke-linecap="round"/><path d="M6.75 6.55a1.75 1.75 0 0 1 2.5 0" fill="none" '
        f'stroke="{C}" stroke-width="1.15" stroke-linecap="round"/>')
FILLED = f'<rect x="7.05" y="9" width="1.9" height="3.75" fill="{C}"/>'
WARN = (f'<rect x="7.35" y="2.9" width="1.3" height="2.4" rx="0.4" fill="{C}"/>'
        f'<circle cx="8" cy="6.35" r="0.68" fill="{C}"/>')
HEAD = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
variants = {"beamland-symbolic": SCREEN + PHONE + ARCS,
            "beamland-sharing-symbolic": SCREEN + PHONE + FILLED + ARCS,
            "beamland-warning-symbolic": SCREEN + PHONE + WARN}
for name, body in variants.items():
    (out / f"{name}.svg").write_text(f"{HEAD}{body}</svg>\n")
# App icon: the symbol in white on a blue rounded square.
glyph = (SCREEN + PHONE + ARCS).replace(C, "#ffffff")
(out / "io.github.beamland.Beamland.svg").write_text(
    '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0" stop-color="#3584e4"/><stop offset="1" stop-color="#1a5fb4"/>'
    '</linearGradient></defs>'
    '<rect x="8" y="8" width="112" height="112" rx="26" fill="url(#g)"/>'
    f'<g transform="translate(24 24) scale(5)">{glyph}</g></svg>\n')
