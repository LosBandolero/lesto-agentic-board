import math, os
ROOT = os.path.dirname(os.path.abspath(__file__))  # this folder, wherever the checkout is (TKT-60)
AMBER, DEEP, CHALK, GRAPHITE = "#ffb224", "#e8930c", "#edece8", "#0b0b0c"

def f(v): return f"{v:.2f}".rstrip("0").rstrip(".")

# ---- Wordmark "Lesto": monoline geometric letters, stroke 6, cap 40, x-height 28 (box 0..127 x 0..40)
def wordmark(color):
    sw = 6
    cx_e, cx_s, tx, ox = 41, 69, 88, 113
    a = math.radians(40)
    e_end = (cx_e + 11*math.cos(a), 26 + 11*math.sin(a))
    def ell(cx, cy, rx, ry, deg): t = math.radians(deg); return (cx+rx*math.cos(t), cy+ry*math.sin(t))
    rx, ry = 7, 5.5
    s0 = ell(cx_s, 20.5, rx, ry, -35); s1 = ell(cx_s, 31.5, rx, ry, 145)
    p = [
      "M3 0V37H24",                                                      # L
      f"M{cx_e-11} 26H{cx_e+11}A11 11 0 1 0 {f(e_end[0])} {f(e_end[1])}",  # e
      f"M{f(s0[0])} {f(s0[1])}A{rx} {ry} 0 0 0 {cx_s} 15A{rx} {ry} 0 0 0 {cx_s-rx} 20.5A{rx} {ry} 0 0 0 {cx_s} 26"
      f"A{rx} {ry} 0 0 1 {cx_s+rx} 31.5A{rx} {ry} 0 0 1 {cx_s} 37A{rx} {ry} 0 0 1 {f(s1[0])} {f(s1[1])}",  # s
      f"M{tx} 4V31A6 6 0 0 0 {tx+6} 37H{tx+10}M{tx-6} 15H{tx+9}",       # t
      f"M{ox-11} 26A11 11 0 1 0 {ox+11} 26A11 11 0 1 0 {ox-11} 26Z",     # o
    ]
    return f'<path d="{"".join(p)}" fill="none" stroke="{color}" stroke-width="{sw}"/>'

# ---- Marks: each returns body for a 64x64 box, given (primary, accent) colours
def handoff(c1, c2):
    # a disc cut on a 20-degree lean; the right half slides up along the cut and hands on
    r, d = 23, math.radians(20)
    up = (math.sin(d), -math.cos(d)); n = (math.cos(d), math.sin(d))
    top = (32 + r*up[0], 32 + r*up[1]); bot = (32 - r*up[0], 32 - r*up[1])
    s, g = 8, 4.8
    v = (s*up[0] + g*n[0], s*up[1] + g*n[1]); h = (v[0]/2, v[1]/2)
    L = f"M{f(top[0]-h[0])} {f(top[1]-h[1])}A{r} {r} 0 0 0 {f(bot[0]-h[0])} {f(bot[1]-h[1])}Z"
    R = f"M{f(top[0]+h[0])} {f(top[1]+h[1])}A{r} {r} 0 0 1 {f(bot[0]+h[0])} {f(bot[1]+h[1])}Z"
    return f'<path d="{L}" fill="{c1}"/><path d="{R}" fill="{c2}"/>'

def pocket(c1, c2):
    # an L whose round inner corner cradles the piece of work, ready to pass it
    return (f'<path d="M7 7h14v27a8 8 0 0 0 8 8h28v14H29A22 22 0 0 1 7 34z" fill="{c1}"/>'
            f'<circle cx="40" cy="24" r="10" fill="{c2}"/>')

def seam(c1, c2):
    # one tile, two teammates; the L of Lesto is only the seam between them
    big = "M6 18A12 12 0 0 1 18 6H27V40H58V46A12 12 0 0 1 46 58H18A12 12 0 0 1 6 46Z"
    small = "M34 6H46A12 12 0 0 1 58 18V33H34Z"
    return f'<path d="{big}" fill="{c1}"/><path d="{small}" fill="{c2}"/>'

CONCEPTS = {"handoff": handoff, "seam": seam, "pocket": pocket}
TITLES = {"handoff": "Lesto, Handoff", "seam": "Lesto, Seam", "pocket": "Lesto, Pocket"}

def svg(vb, body, title, w=None, h=None, extra=""):
    size = f' width="{w}" height="{h}"' if w else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{vb}"{size} role="img" aria-label="Lesto">\n'
            f'  <title>{title}</title>\n{extra}  {body}\n</svg>\n')

def build(name, fn):
    d = f"{ROOT}/{name}"; os.makedirs(d, exist_ok=True)
    # mark.svg: adapts to light/dark (works as an SVG favicon); default = light-background colours
    style = ("  <style>.p{fill:%s;stroke:%s}.a{fill:%s;stroke:%s}@media (prefers-color-scheme:dark){.p{fill:%s;stroke:%s}.a{fill:%s;stroke:%s}}</style>\n"
             % (GRAPHITE, GRAPHITE, DEEP, DEEP, CHALK, CHALK, AMBER, AMBER))
    body = fn("P", "A")
    if 'stroke="P"' in body and 'fill="none"' in body:
        style = style.replace(".p{fill:", ".p{fill:none;stroke:").replace(".a{fill:", ".a{fill:none;stroke:")
        style = style.replace("none;stroke:%s;stroke" % GRAPHITE, "none;stroke").replace("none;stroke:%s;stroke" % DEEP, "none;stroke")
        style = style.replace("none;stroke:%s;stroke" % CHALK, "none;stroke").replace("none;stroke:%s;stroke" % AMBER, "none;stroke")
        body = body.replace('stroke="P"', 'class="p"').replace('stroke="A"', 'class="a"').replace(' fill="none"', '')
    else:
        body = body.replace(' stroke="P"', '').replace(' stroke="A"', '').replace('fill="P"', 'class="p"').replace('fill="A"', 'class="a"')
    open(f"{d}/mark.svg", "w").write(svg("0 0 64 64", body, TITLES[name] + " mark", extra=style))
    open(f"{d}/mark-dark.svg", "w").write(svg("0 0 64 64", fn(CHALK, AMBER), TITLES[name] + " mark, for dark backgrounds"))
    open(f"{d}/mark-mono.svg", "w").write(svg("0 0 64 64", f'<g>{fn("currentColor", "currentColor")}</g>', TITLES[name] + " mark, one colour"))
    tile = f'<rect width="64" height="64" rx="14" fill="{GRAPHITE}"/><g transform="translate(32 32) scale(.74) translate(-32 -32)">{fn(CHALK, AMBER)}</g>'
    open(f"{d}/icon.svg", "w").write(svg("0 0 64 64", tile, TITLES[name] + " app icon"))
    fav = f'<rect width="64" height="64" rx="12" fill="{GRAPHITE}"/><g transform="translate(32 32) scale(.9) translate(-32 -32)">{fn(CHALK, AMBER)}</g>'
    open(f"{d}/favicon-tile.svg", "w").write(svg("0 0 64 64", fav, TITLES[name] + " favicon tile (tighter padding for 16/32px)"))
    for mode, bg, c1, c2 in (("dark", GRAPHITE, CHALK, AMBER), ("light", "#ffffff", GRAPHITE, DEEP)):
        # lockup: mark 64 high, wordmark 40 high (cap) sitting on the mark's optical baseline
        body = (f'<rect width="232" height="88" fill="{bg}"/>'
                f'<g transform="translate(12 12)">{fn(c1, c2)}</g>'
                f'<g transform="translate(92 24)">{wordmark(c1)}</g>')
        open(f"{d}/lockup-{mode}.svg", "w").write(svg("0 0 232 88", body, TITLES[name] + f" lockup, {mode}"))

for n, fn in CONCEPTS.items(): build(n, fn)

# overview sheet: 3 concepts x (large on dark, large on light, 32px, 16px on both, mono)
cols = list(CONCEPTS)
W, H = 1200, 860
parts = [f'<rect width="{W}" height="{H}" fill="#1a1a1d"/>']
for i, n in enumerate(cols):
    fn = CONCEPTS[n]; x0 = 20 + i*390
    parts.append(f'<rect x="{x0}" y="20" width="370" height="820" rx="16" fill="{GRAPHITE}"/>')
    parts.append(f'<rect x="{x0}" y="430" width="370" height="410" rx="16" fill="#ffffff"/><rect x="{x0}" y="430" width="370" height="20" fill="#ffffff"/>')
    parts.append(f'<g transform="translate({x0+105} 50) scale(2.5)">{fn(CHALK, AMBER)}</g>')
    parts.append(f'<g transform="translate({x0+60} 240) scale(1.1)"><g transform="translate(0 0)">{fn(CHALK, AMBER)}</g><g transform="translate(80 12)">{wordmark(CHALK)}</g></g>')
    sm = lambda x, y, s, a, b: f'<g transform="translate({x} {y}) scale({s/64})">{fn(a, b)}</g>'
    parts.append(sm(x0+60, 340, 32, CHALK, AMBER) + sm(x0+120, 348, 16, CHALK, AMBER) + sm(x0+170, 340, 32, CHALK, CHALK) + sm(x0+230, 348, 16, CHALK, CHALK))
    parts.append(f'<g transform="translate({x0+300} 340) scale(.5)"><rect width="64" height="64" rx="14" fill="#2a2a2e"/><g transform="translate(32 32) scale(.74) translate(-32 -32)">{fn(CHALK, AMBER)}</g></g>')
    parts.append(f'<g transform="translate({x0+105} 460) scale(2.5)">{fn(GRAPHITE, DEEP)}</g>')
    parts.append(f'<g transform="translate({x0+60} 650) scale(1.1)">{fn(GRAPHITE, DEEP)}<g transform="translate(80 12)">{wordmark(GRAPHITE)}</g></g>')
    parts.append(sm(x0+60, 760, 32, GRAPHITE, DEEP) + sm(x0+120, 768, 16, GRAPHITE, DEEP) + sm(x0+170, 760, 32, GRAPHITE, GRAPHITE) + sm(x0+230, 768, 16, GRAPHITE, GRAPHITE))
    parts.append(f'<g transform="translate({x0+300} 760) scale(.5)"><rect width="64" height="64" rx="14" fill="{GRAPHITE}"/><g transform="translate(32 32) scale(.74) translate(-32 -32)">{fn(CHALK, AMBER)}</g></g>')
open(f"{ROOT}/overview.svg", "w").write(svg(f"0 0 {W} {H}", "".join(parts), "Lesto logo finalists: Handoff, Stride, Pocket", W, H))
print("ok")
