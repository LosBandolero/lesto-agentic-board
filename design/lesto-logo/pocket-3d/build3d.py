"""Pocket 3D: hand-written SVG (gradients + blur filters only) from Pocket's own geometry.
Same L path and dot as design/lesto-logo/pocket; no raster inputs, no AI generation."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from build import wordmark  # the flat Lesto wordmark, drawn as paths

OUT = os.path.dirname(os.path.abspath(__file__))
L = "M7 7h14v27a8 8 0 0 0 8 8h28v14H29A22 22 0 0 1 7 34z"   # Pocket's L, unchanged
DOT = (40, 24, 10)                                         # Pocket's dot, unchanged
CHALK, GRAPHITE, AMBER, DEEP = "#edece8", "#0b0b0c", "#ffb224", "#e8930c"

# Material presets. Light comes from the top left.
V = {
 "satin": dict(face=("#fbfaf7", "#d6d4ce"), side=("#a19f99", "#6a6863"), depth=1.8,
               bevel=(.95, .22, 1.1, .35), amb=(2.2, .7, 3.0), sphere=("#fff3d6", "#ffc548", AMBER, DEEP, "#a85f00"),
               spec=.95, contact=(.9, .55), glass=False, tile=("#232327", GRAPHITE)),
 "clay":  dict(face=("#f4f3ef", "#e0ded8"), side=("#c4c0b7", "#97938a"), depth=2.4,
               bevel=(.75, .16, 2.2, 1.1), amb=(3.2, .55, 3.6), sphere=("#ffdc94", "#ffbd3e", AMBER, "#df8d0b", "#b97300"),
               spec=0, contact=(1.4, .45), glass=False, tile=("#1f1e1c", "#0e0d0c")),
 "frost": dict(face=("#ffffff", CHALK), side=("#ffffff", CHALK), depth=1.6,
               bevel=(1.0, .0, .9, .2), amb=(2.6, .45, 2.6), sphere=("#fff3d6", "#ffc548", AMBER, DEEP, "#a85f00"),
               spec=.95, contact=(.9, .5), glass=True, tile=("#232327", GRAPHITE)),
}
# On a light background the L turns graphite and the dot Deep Amber, as in the flat mark.
LIGHT = dict(face=("#3b3b40", GRAPHITE), side=("#000000", "#000000"), bevelc="#ffffff",
             sphere=("#ffe7b3", "#f6ad35", DEEP, "#d07f06", "#8f5200"))

def defs(p, light=False, k=""):
    face = LIGHT["face"] if light else p["face"]; side = LIGHT["side"] if light else p["side"]
    sph = LIGHT["sphere"] if light else p["sphere"]
    hi, lo, _, bb = p["bevel"]; glass = p["glass"] and not light
    fo = (".34", ".12") if glass else ("1", "1")
    return f'''<defs>
  <linearGradient id="face{k}" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{face[0]}" stop-opacity="{fo[0]}"/><stop offset="1" stop-color="{face[1]}" stop-opacity="{fo[1]}"/></linearGradient>
  <linearGradient id="side{k}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{side[0]}" stop-opacity="{'.28' if glass else '1'}"/><stop offset="1" stop-color="{side[1]}" stop-opacity="{'.18' if glass else '1'}"/></linearGradient>
  <linearGradient id="bevel{k}" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#fff" stop-opacity="{hi*(.45 if light else 1)}"/><stop offset=".5" stop-color="#fff" stop-opacity="0"/><stop offset="1" stop-color="#000" stop-opacity="{lo}"/></linearGradient>
  <radialGradient id="sph{k}" cx=".36" cy=".3" r=".78"><stop offset="0" stop-color="{sph[0]}"/><stop offset=".2" stop-color="{sph[1]}"/><stop offset=".55" stop-color="{sph[2]}"/><stop offset=".86" stop-color="{sph[3]}"/><stop offset="1" stop-color="{sph[4]}"/></radialGradient>
  <radialGradient id="bounce{k}" cx=".72" cy=".86" r=".5"><stop offset="0" stop-color="#ffe2a6" stop-opacity=".55"/><stop offset="1" stop-color="#ffe2a6" stop-opacity="0"/></radialGradient>
  <radialGradient id="glow{k}" cx="40" cy="24" r="26" gradientUnits="userSpaceOnUse"><stop offset="0" stop-color="{AMBER}" stop-opacity=".38"/><stop offset="1" stop-color="{AMBER}" stop-opacity="0"/></radialGradient>
  <linearGradient id="tile{k}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="{p['tile'][0]}"/><stop offset="1" stop-color="{p['tile'][1]}"/></linearGradient>
  <linearGradient id="rim{k}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".16"/><stop offset=".35" stop-color="#fff" stop-opacity="0"/></linearGradient>
  <clipPath id="clipL{k}"><path d="{L}"/></clipPath>
  <filter id="amb{k}" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="{p['amb'][0]}"/></filter>
  <filter id="soft{k}" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="{p['contact'][0]}"/></filter>
  <filter id="wide{k}" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="2.4"/></filter>
  <filter id="bev{k}" x="-10%" y="-10%" width="120%" height="120%"><feGaussianBlur stdDeviation="{bb}"/></filter>
  <filter id="spec{k}" x="-100%" y="-100%" width="300%" height="300%"><feGaussianBlur stdDeviation=".55"/></filter>
</defs>'''

def mark3d(p, light=False, k=""):
    cx, cy, r = DOT; sh = .32 if light else 1   # shadows are lighter on a white page
    amb_sd, amb_op, amb_dy = p["amb"]; _, _, bw, _ = p["bevel"]; glass = p["glass"] and not light
    parts = []
    if glass:   # the sphere's warm light shows through the frosted L
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="26" fill="url(#glow{k})"/>')
    parts += [
      # soft ambient shadow under the L, falling down-right
      f'<path d="{L}" transform="translate(.8 {amb_dy})" fill="#000" opacity="{amb_op*sh:.2f}" filter="url(#amb{k})"/>',
      # extrusion: the same L, dropped by its depth
      f'<path d="{L}" transform="translate(0 {p["depth"]})" fill="url(#side{k})"/>',
      # top face, then an edge light / bevel kept inside the shape
      f'<path d="{L}" fill="url(#face{k})"/>',
      f'<g clip-path="url(#clipL{k})"><path d="{L}" fill="none" stroke="url(#bevel{k})" stroke-width="{bw*2}" filter="url(#bev{k})"/></g>',
    ]
    if glass:
        parts.append(f'<path d="{L}" fill="none" stroke="#fff" stroke-opacity=".55" stroke-width="1" clip-path="url(#clipL{k})"/>')
    parts += [
      # sphere: wide soft shadow + tight contact shadow, then the ball, bounce light and specular
      f'<circle cx="{cx+2.2}" cy="{cy+3.4}" r="{r}" fill="#000" opacity="{.5*sh:.2f}" filter="url(#wide{k})"/>',
      f'<circle cx="{cx+.9}" cy="{cy+1.6}" r="{r-.4}" fill="#000" opacity="{p["contact"][1]*sh:.2f}" filter="url(#soft{k})"/>',
      f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="url(#sph{k})"/>',
      f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="url(#bounce{k})"/>',
    ]
    if p["spec"]:
        parts.append(f'<ellipse cx="{cx-3.6}" cy="{cy-4.3}" rx="2.9" ry="1.9" transform="rotate(-35 {cx-3.6} {cy-4.3})" fill="#fff" opacity="{p["spec"]}" filter="url(#spec{k})"/>')
        parts.append(f'<circle cx="{cx-3.9}" cy="{cy-4.5}" r=".9" fill="#fff"/>')
    return "".join(parts)

def svg(vb, body, title, w=None, h=None):
    size = f' width="{w}" height="{h}"' if w else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vb}"{size} role="img" aria-label="Lesto">\n'
            f'  <title>{title}</title>\n{body}\n</svg>\n')

for name, p in V.items():
    d = f"{OUT}/{name}"; os.makedirs(d, exist_ok=True)
    tile = (f'<rect width="64" height="64" rx="14" fill="url(#tile)"/>'
            f'<rect x=".4" y=".4" width="63.2" height="63.2" rx="13.6" fill="none" stroke="url(#rim)" stroke-width=".8"/>'
            f'<g transform="translate(32 32) scale(.74) translate(-32 -32)">{mark3d(p)}</g>')
    open(f"{d}/icon-3d.svg", "w").write(svg("0 0 64 64", defs(p) + tile, f"Lesto, Pocket 3D ({name}) app icon"))
    open(f"{d}/mark-3d-dark.svg", "w").write(svg("0 0 64 64", defs(p) + mark3d(p), f"Lesto, Pocket 3D ({name}) mark, for dark backgrounds"))
    open(f"{d}/mark-3d-light.svg", "w").write(svg("0 0 64 64", defs(p, True) + mark3d(p, True), f"Lesto, Pocket 3D ({name}) mark, for light backgrounds"))
    for mode, bg, ink, light in (("dark", GRAPHITE, CHALK, False), ("light", "#ffffff", GRAPHITE, True)):
        body = (defs(p, light) + f'<rect width="232" height="88" fill="{bg}"/>'
                f'<g transform="translate(12 12)">{mark3d(p, light)}</g>'
                f'<g transform="translate(92 24)">{wordmark(ink)}</g>')
        open(f"{d}/lockup-3d-{mode}.svg", "w").write(svg("0 0 232 88", body, f"Lesto, Pocket 3D ({name}) lockup, {mode}"))
print("ok")
