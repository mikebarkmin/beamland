"""Generate Beamland's landscape launcher and monochrome tray icons."""
import sys
from pathlib import Path

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)

# The lower-left corner of the display follows the outer casting wave.
frame = "M 6,48 V 34 Q 6,14 26,14 H 102 Q 122,14 122,34 V 90 Q 122,110 102,110 H 68 A 62,62 0 0 0 6,48 Z"
screen = "M 13,44.4 V 34 Q 13,21 26,21 H 102 Q 115,21 115,34 V 90 Q 115,103 102,103 H 71.6 A 66,66 0 0 0 13,44.4 Z"

launcher = f"""<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">
  <defs>
    <linearGradient id="rim" x2="0" y2="1">
      <stop stop-color="#454491"/><stop offset="1" stop-color="#292763"/>
    </linearGradient>
    <linearGradient id="sky" x2="0.35" y2="1">
      <stop stop-color="#16174e"/><stop offset=".52" stop-color="#4741bb"/>
      <stop offset="1" stop-color="#a88fff"/>
    </linearGradient>
    <linearGradient id="beam" x1=".24" y1=".8" x2=".86" y2=".08">
      <stop stop-color="#fff"/><stop offset=".45" stop-color="#89fff9"/>
      <stop offset="1" stop-color="#60e9ff" stop-opacity=".22"/>
    </linearGradient>
    <linearGradient id="ridge" x1="0" x2="1" y2=".15">
      <stop stop-color="#0cccdf"/><stop offset="1" stop-color="#72ffd9"/>
    </linearGradient>
    <linearGradient id="hill" x1="0" x2=".9" y2=".5">
      <stop stop-color="#117bcc"/><stop offset="1" stop-color="#1257ad"/>
    </linearGradient>
    <linearGradient id="signal" x2=".25" y2="1">
      <stop stop-color="#64fdec"/><stop offset=".55" stop-color="#22d6e0"/>
      <stop offset="1" stop-color="#00afd5"/>
    </linearGradient>
    <clipPath id="display"><path d="{screen}"/></clipPath>
  </defs>
  <path fill="#191747" transform="translate(0 5)" d="{frame}"/>
  <path fill="url(#rim)" d="{frame}"/>
  <g clip-path="url(#display)">
    <path fill="url(#sky)" d="M12 20H116V105H12Z"/>
    <path fill="url(#beam)" d="M6 110L71 18H119V54Z"/>
    <path fill="#fff" opacity=".22" d="M6 110L83 19H104Z"/>
    <g fill="#fff">
      <circle cx="27" cy="39" r="1.6"/>
      <circle cx="52" cy="30" r="1.25"/>
      <circle cx="108" cy="49" r="1.15"/>
      <path d="M88 25Q89 37 100 38Q89 39 88 51Q87 39 76 38Q87 37 88 25Z"/>
    </g>
    <path fill="#8985ff" d="M14 67L41 49Q44 47 47 50L83 83V110H14Z"/>
    <path fill="url(#ridge)" d="M27 93L73 51Q77 47 81 51L116 86V110H27Z"/>
    <path fill="#179cd3" d="M77 49Q79 49 81 51L116 86V105H56L82 72Z"/>
    <path fill="url(#hill)" d="M30 64Q61 63 94 96L111 108H30Z"/>
    <path fill="#253394" d="M53 109Q76 86 117 67V109Z"/>
  </g>
  <g fill="none" stroke-width="10" stroke-linecap="round">
    <path stroke="#0079a7" transform="translate(0 4)" d="M11 62A43 43 0 0 1 54 105M11 81A24 24 0 0 1 35 105"/>
    <path stroke="url(#signal)" d="M11 62A43 43 0 0 1 54 105M11 81A24 24 0 0 1 35 105"/>
  </g>
  <circle fill="#0079a7" cx="13" cy="107" r="7"/>
  <circle fill="#14cce3" cx="13" cy="103" r="7"/>
</svg>
"""
(out / "io.github.beamland.Beamland.svg").write_text(launcher)

# Solid paths also work in symbolic icon renderers that ignore SVG strokes.
waves = "M1 7A8 8 0 0 1 9 15H7A6 6 0 0 0 1 9ZM1 10A5 5 0 0 1 6 15H4A3 3 0 0 0 1 12ZM1 13A2 2 0 0 1 3 15H1Z"
outline = "M1 6V3Q1 1 3 1H14Q16 1 16 3V12Q16 14 14 14H10V12H14V3H3V6Z"
variants = {
    "beamland-symbolic": outline,
    "beamland-sharing-symbolic": outline + "M7 4L12 7L7 10Z",
    "beamland-warning-symbolic": outline + "M8 4H10V8H8ZM8 9H10V11H8Z",
}
for name, display in variants.items():
    (out / f"{name}.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">\n'
        f'  <path fill="#2e3436" d="{display}"/>\n'
        f'  <path fill="#2e3436" d="{waves}"/>\n'
        '</svg>\n')
