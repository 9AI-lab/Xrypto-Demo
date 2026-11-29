"""Build site/demo/index.html: the live panel on top of the recorded run.

    python3 site_src/build_site.py
"""
import json
from pathlib import Path

SRC = Path(__file__).parent
OUT = SRC.parent / "site" / "demo" / "index.html"

HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Xrypto Assurance Demo</title>
<meta name="description" content="Watch Claude and Gemini agents compete for a task while Xrypto verifies the work before releasing payment.">
<link rel="icon" href="../assets/favicon.svg" type="image/svg+xml">
"""

EXTRA_CSS = """
:root { padding-top: env(safe-area-inset-top, 0px); padding-bottom: env(safe-area-inset-bottom, 0px) }
body { margin: 0 }
.quote { font-size: 15px; border-left: 3px solid var(--accent); padding-left: 12px; color: var(--ink) }
.reply { display: grid; gap: 10px; font-size: 14px }
.steps { margin: 0; padding-left: 20px; display: grid; gap: 6px; font-size: 13.5px }
.steps .dt { color: var(--muted); overflow-wrap: anywhere }
.formula { color: var(--muted); font-size: 14px; max-width: 80ch }
.formula b { color: var(--ink) }
.job > .head .who { color: var(--muted); font-size: 13px }
h4.att { margin: 4px 0 -6px; font: 600 13px var(--display); color: var(--accent) }
table.api td:first-child { white-space: nowrap }
.note h3 { font-size: 16px }
.live { background: var(--surface); border: 1px solid var(--line); border-radius: 14px; padding: 20px }
.live-head { display: grid; gap: 8px }
.presets { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 10px }
.preset { display: flex; gap: 10px; align-items: flex-start; border: 1px solid var(--line); border-radius: 10px; padding: 12px; cursor: pointer; min-width: 0 }
.preset:has(input:checked) { border-color: var(--accent); background: var(--accent-soft) }
.preset input { margin-top: 3px; accent-color: var(--accent) }
.p-body { display: grid; gap: 4px; min-width: 0 }
.p-title { font-weight: 600 }
.p-meta { color: var(--muted); font-size: 11.5px; overflow-wrap: anywhere }
.live-actions { display: flex; flex-wrap: wrap; gap: 12px; align-items: center }
.run-btn { font: 700 15px var(--body); background: linear-gradient(180deg, #f0d68a, #d4af37 55%, #b38b25); color: #1c1505; border: 0; border-radius: 8px; padding: 10px 20px; cursor: pointer }
.run-btn:disabled { opacity: .5; cursor: default }
.run-btn:focus-visible, .preset:focus-within { outline: 2px solid var(--accent); outline-offset: 2px }
.live-out { display: grid; gap: 14px }
.track li.pending { background: transparent; color: var(--muted); font-style: italic }
.recorded { border-top: 1px solid var(--line); padding-top: 8px }
.xr-bar { border-bottom: 1px solid var(--line); background: var(--surface) }
.xr-bar .in { max-width: 1120px; margin: 0 auto; padding: 12px max(16px, env(safe-area-inset-right, 0px)) 12px max(16px, env(safe-area-inset-left, 0px)); display: flex; flex-wrap: wrap; gap: 6px 18px; align-items: center; font-size: 14.5px }
.xr-bar a { color: var(--ink); text-decoration: none; font-weight: 600 } .xr-bar a:hover { color: var(--accent) }
.xr-bar .home { font: 700 17px var(--display); margin-right: auto }
"""


def main():
    trace = json.loads((SRC / "trace.json").read_text())
    css = (SRC / "base.css").read_text() + EXTRA_CSS
    body = (SRC / "page_body.html").read_text().replace("__TRACE__", json.dumps(trace).replace("</", "<\\/"))
    panel = (SRC / "live_panel.html").read_text()
    # Live panel goes right after the page header; the recorded run follows.
    marker = '  <section class="inner" aria-labelledby="buy">'
    body = body.replace(marker, panel + '\n  <p class="eyebrow recorded">Recorded run with every detail</p>\n' + marker, 1)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    # Site bar so the demo links back to the rest of xrypto.io (relative links work on Netlify and in previews).
    bar = ('<nav class="xr-bar" aria-label="Site"><div class="in"><a class="home" href="../">Xrypto</a>'
           '<a href="../agents/">Agents</a><a href="../about/">About us</a><a href="../team/">Meet the team</a><a href="../privacy/">Privacy</a>'
           '<a href="../terms/">Terms</a></div></nav>\n')
    OUT.write_text(HEAD + "<style>\n" + css + "</style>\n</head>\n<body>\n" + bar + body + "\n</body>\n</html>\n")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
