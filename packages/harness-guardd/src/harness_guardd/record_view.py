"""Static private handoff. No external scripts, fonts or automatic media loads."""

from html import escape

from harness_tickets.contract import Document

STYLE = """
:root{color-scheme:light dark;--paper:#fcfcf9;--ink:#192c2c;--soft:#516565;--line:#d5dfda;
--accent:#05685c;--tint:#e1f3eb;--mono:ui-monospace,SFMono-Regular,Consolas,monospace}
@media(prefers-color-scheme:dark){:root{--paper:#132020;--ink:#eef5f2;--soft:#afc2bd;--line:#394d4a;--accent:#83e1c4;--tint:#243e38}}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.6 system-ui,sans-serif}
main{width:min(780px,100%);margin:auto;padding:36px 26px 52px;overflow-wrap:anywhere}
header,footer,.row,.heading{display:flex;align-items:center;gap:14px}
header{justify-content:space-between;border-bottom:1px solid var(--line);padding-bottom:18px}
header b{font-size:14px;letter-spacing:-.02em}header b::before{content:"";display:inline-block;width:12px;height:12px;
margin-right:10px;border:2px solid var(--accent);border-radius:2px;box-shadow:3px 3px var(--paper),5px 5px var(--accent)}
.scope{background:var(--tint);color:var(--accent);padding:3px 11px;font-size:13px;border-radius:4px}
h1,h2,p{margin:0}h1{font:500 clamp(29px,5vw,39px)/1.15 Georgia,serif;letter-spacing:-.033em}
.heading{margin:36px 0 10px;justify-content:space-between;align-items:baseline;flex-wrap:wrap}
small,footer,summary{color:var(--soft)}code,.type{font:13px/1.6 var(--mono)}code{color:var(--soft)}
.brief{white-space:pre-wrap;line-height:1.75;max-width:70ch;padding-bottom:12px}
h2{font-size:17px;font-weight:600;letter-spacing:-.015em;margin-top:30px;padding-bottom:10px}
.row{border-top:1px solid var(--line);padding:14px 0}.item{flex:1;min-width:0}.item b{font-size:15px}
small{display:block;font-size:13px}.type{font-size:11px;letter-spacing:.04em;color:var(--accent);
min-width:64px;text-transform:uppercase}.place{font:13px/1.55 var(--mono);font-variant-numeric:tabular-nums}
a{color:var(--accent);text-decoration-thickness:1px;text-underline-offset:4px;font-size:14px;white-space:nowrap;padding:9px 2px}
a:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
summary{cursor:pointer;padding:12px 0;font-weight:600;font-size:14px}
details{margin-top:20px}footer{margin-top:36px;border-top:1px solid var(--line);padding-top:18px;font-size:13px}
@media(max-width:540px){main{padding:22px 18px}.heading{margin-top:27px;gap:6px}.row{display:grid;
grid-template-columns:1fr auto;gap:2px 12px}.type{min-width:0}.item{grid-column:1}.place{grid-column:1}
a{grid-column:2;grid-row:1/4}.brief{font-size:15px}header{gap:6px}}
"""


def moment(ms: int) -> str:
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


def size(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    if n >= 1000:
        return f"{n / 1000:.1f} KB"
    return f"{n} B"


def render(record: Document, summary: str, urls: dict[tuple[str, str], str]) -> str:
    title = escape(record["issue"] or record["project"])
    parts = [
        f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><meta name="robots" content="noindex,nofollow">
<title>{title} · Handoff</title><style>{STYLE}</style><main>
<header><b>Workspace handoff</b><span class="scope">Private record</span></header>
<div class="heading"><h1>{title}</h1><code>Revision {escape(record["revision"])}</code></div>
<p class="brief">{escape(summary.strip())}</p>"""
    ]
    if record["assets"]:
        parts.append("<h2>Files and moments</h2>")
    for label, row in sorted(record["assets"].items()):
        url = escape(urls[(row["id"], row["version_id"])], quote=True)
        place = ""
        if "page" in row:
            place = f"Page {row['page']}"
        if "start_ms" in row:
            place = moment(row["start_ms"])
            if "end_ms" in row:
                place += " – " + moment(row["end_ms"])
        source = " · Source checksum only" if row.get("sha256") is None else ""
        kind = "video" if row["kind"] == "walkthrough" else row["kind"]
        parts.append(f"""<div class="row"><span class="type">{escape(kind)}</span>
<div class="item"><b>{escape(label)}</b><small>{escape(row["content_type"])} · {size(row["size"])}{source}</small></div>
<span class="place">{place}</span>
<a target="_blank" rel="noopener noreferrer" aria-label="Open {escape(label)} in a new tab" href="{url}">Open ↗</a></div>""")
    if len(record["parts"]) > 1:
        parts.append("<details><summary>Selected text and evidence</summary>")
        for label, row in sorted(record["parts"].items()):
            if label != "summary":
                parts.append(f"""<div class="row"><span class="type">{escape(row["kind"])}</span>
<div class="item"><b>{escape(label)}</b><small>{size(row["size"])}</small></div></div>""")
        parts.append(
            "<small>Use the private receipt and the selected name to open the excerpt in Harness.</small></details>"
        )
    parts.append(
        "<footer>Check the current assignment and pending decisions before resuming work.</footer></main></html>"
    )
    return "".join(parts)
