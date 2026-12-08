from skillm.dashboard.page_script import _PAGE_JS

# The page (R23b: nothing is loaded from the network; R24d: every value from a skill,
# a log or a clone is put in with `textContent`, never as markup). The two nonce
# placeholders are filled per response, so the script and the style run only with the
# server's own nonce under the Content-Security-Policy.

_PAGE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #fbfbfa; --fg: #1d1d1f; --muted: #6b6b70; --line: #e4e4e2; --card: #fff; --on-color: #fff;
  --installed: #2f7d4f; --shelved: #2f63b5; --project: #8a5a12; --library: #6b6b70; --remove: #b3261e;
  --pass: #2f7d4f; --warn: #a86a00; --block: #b3261e; --incomplete: #7a4fb5; --accent: #2f63b5;
  --hover: rgba(0,0,0,.035); --hh: 120px;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #161618; --fg: #ececec; --muted: #9a9aa0; --line: #2c2c30; --card: #1e1e21; --on-color: #121214;
    --installed: #5cc28a; --shelved: #7aa7f0; --project: #e0a84a; --library: #a0a0a8; --remove: #f07a72;
    --pass: #5cc28a; --warn: #e0a84a; --block: #f07a72; --incomplete: #b99af0; --accent: #7aa7f0;
    --hover: rgba(255,255,255,.05); }
}
* { box-sizing: border-box; }
body { margin: 0; font: 14px/1.45 system-ui, sans-serif; background: var(--bg); color: var(--fg); }
header#hdr { position: sticky; top: 0; z-index: 10; background: var(--bg); border-bottom: 1px solid var(--line); padding: 6px 20px 0; }
.top { display: flex; align-items: center; gap: 12px; }
h1 { font-size: 16px; margin: 0; white-space: nowrap; }
.meta { color: var(--muted); font-size: 12px; flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.strip { display: flex; flex-wrap: wrap; align-items: flex-start; gap: 6px 28px; padding: 6px 0 4px; }
.listings { display: flex; flex-direction: column; gap: 3px; flex: 1 1 0; min-width: 640px; }
.lrow { display: grid; grid-template-columns: 90px 240px 140px 1fr; column-gap: 10px; align-items: center; font-size: 12px; font-variant-numeric: tabular-nums; }
.lrow .lname { font-weight: 600; font-size: 13px; }
.lrow .lfig { white-space: nowrap; text-align: right; }
.lrow .ldet { color: var(--muted); min-width: 0; }
.lrow .lsub { grid-column: 2 / -1; color: var(--muted); margin-top: -1px; }
.side { display: flex; flex-direction: column; gap: 4px; flex: 0 0 230px; }
.bar { position: relative; display: flex; height: 8px; background: var(--line); border-radius: 4px; margin: 3px 0; overflow: hidden; }
.bar span { display: block; height: 100%; }
.bar .s1 { background: var(--installed); } .bar .s2 { background: var(--shelved); } .bar .s3 { background: var(--library); }
.marker { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--fg); opacity: .7; }
.sw { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 3px; }
.sw.s1 { background: var(--installed); } .sw.s2 { background: var(--shelved); } .sw.s3 { background: var(--library); }
.over { color: var(--block); }
.warnings { color: var(--warn); }
.muted { color: var(--muted); }
.small { font-size: 12px; color: var(--muted); }
.nowrap { white-space: nowrap; }
nav { display: flex; gap: 2px; }
button.tab { border: 0; border-bottom: 2px solid transparent; border-radius: 0; background: transparent; padding: 5px 14px; font-weight: 600; color: var(--muted); }
button.tab[aria-current="page"] { color: var(--fg); border-bottom-color: var(--accent); }
.count { font-weight: 400; font-size: 11px; color: var(--muted); }
.count.bad { color: var(--block); font-weight: 600; }
.controls, .filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 12px 0; }
.spacer { flex: 1; }
input, select { font: inherit; padding: 4px 8px; border: 1px solid var(--line); border-radius: 6px; background: var(--card); color: var(--fg); }
input[type=number] { width: 84px; font-size: 12px; padding: 2px 6px; }
input[type=checkbox] { padding: 0; }
button { font: inherit; padding: 4px 10px; border: 1px solid var(--line); border-radius: 6px; background: var(--card); color: var(--fg); cursor: pointer; }
button:hover:enabled { border-color: var(--muted); }
button:disabled { opacity: .5; cursor: default; }
button.primary { background: var(--accent); color: var(--on-color); border-color: var(--accent); }
button.sm { font-size: 12px; padding: 2px 8px; }
button.lk { white-space: nowrap; border: 0; background: transparent; padding: 0; color: var(--accent); font-size: 12px; text-decoration: underline; }
button.ex { border: 0; background: transparent; padding: 0 4px 0 0; color: var(--muted); font-size: 12px; text-decoration: none; }
button:focus-visible, input:focus-visible, select:focus-visible, summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
main { padding: 0 20px 80px; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { position: sticky; top: var(--hh); z-index: 3; background: var(--bg); font-size: 12px; color: var(--muted); font-weight: 600; white-space: nowrap; border-bottom: 0; box-shadow: inset 0 -1px var(--line); }
th button { border: 0; background: transparent; padding: 0; font-size: 12px; font-weight: 600; color: var(--muted); }
th.r, td.num { text-align: right; }
td.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
tbody tr:hover td { background: var(--hover); }
tr.changed td:first-child { box-shadow: inset 3px 0 var(--project); }
.name { font-weight: 600; white-space: nowrap; }
.nw { white-space: nowrap; }
.ell { display: inline-block; vertical-align: bottom; max-width: 330px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.desc { max-width: 460px; }
.dline { display: flex; align-items: baseline; }
.namecol { width: 36%; }
.dfull { max-width: 460px; white-space: normal; overflow-wrap: anywhere; }
.mono, code { font-family: ui-monospace, monospace; font-size: 12px; overflow-wrap: anywhere; }
code { background: var(--line); padding: 0 4px; border-radius: 3px; }
.tiers { display: inline-flex; border: 1px solid var(--line); border-radius: 6px; overflow: hidden; }
.tiers button { border: 0; border-radius: 0; padding: 3px 7px; font-size: 12px; background: transparent; }
.tiers button + button { border-left: 1px solid var(--line); }
.tiers button[aria-pressed="true"] { color: var(--on-color); opacity: 1; }
.tiers button[aria-pressed="true"][data-t="installed"] { background: var(--installed); }
.tiers button[aria-pressed="true"][data-t="shelved"] { background: var(--shelved); }
.tiers button[aria-pressed="true"][data-t="library"] { background: var(--library); }
.tag, .badge { display: inline-block; font-size: 11px; padding: 0 6px; border-radius: 4px; border: 1px solid var(--line); color: var(--muted); white-space: nowrap; }
.badge { margin-left: 6px; }
.v-pass { border-color: var(--pass); color: var(--pass); }
.v-warn { border-color: var(--warn); color: var(--warn); }
.v-block { border-color: var(--block); color: var(--block); }
.v-incomplete { border-color: var(--incomplete); color: var(--incomplete); }
.t-real { border-color: var(--warn); color: var(--warn); font-weight: 400; }
.chip { display: inline-block; font-size: 11px; padding: 0 6px; border-radius: 4px; border: 1px solid var(--project); color: var(--project); font-weight: 600; }
.st-active { color: var(--installed); } .st-dormant { color: var(--warn); } .st-unused { color: var(--remove); } .st-new { color: var(--accent); }
.msg { margin-top: 4px; font-size: 12px; max-width: 190px; white-space: normal; overflow-wrap: anywhere; }
.msg.done { color: var(--pass); } .msg.refused, .msg.failed, .msg.busy, .msg.blocked { color: var(--block); }
.msg.flagged, .msg.confirm_trash, .msg.confirm_replace, .msg.working { color: var(--warn); }
.spin { display: inline-block; width: 9px; height: 9px; margin-right: 4px; vertical-align: -1px; border: 2px solid currentColor; border-right-color: transparent; border-radius: 50%; animation: spin 0.8s linear infinite; }
.secs { margin-left: 4px; color: var(--muted); font-variant-numeric: tabular-nums; }
@keyframes spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .spin { animation: none; } }
.panel { margin-top: 5px; padding: 6px 8px; border: 1px solid var(--line); border-left: 3px solid var(--warn); border-radius: 6px; background: var(--card); width: 190px; max-width: 100%; font-size: 12px; white-space: normal; }
.panel p { margin: 3px 0; }
.panel label { display: block; margin: 4px 0; }
.panel input, .panel select { font-size: 12px; padding: 2px 6px; max-width: 100%; }
.panel button { margin: 4px 4px 0 0; font-size: 12px; padding: 2px 8px; }
pre.skilltext { max-height: 22rem; overflow: auto; white-space: pre-wrap; word-break: break-word; border: 1px solid var(--line); padding: 6px; background: var(--bg); font-size: 12px; }
ul.plain { margin: 3px 0; padding-left: 18px; }
input.note { width: 100%; min-width: 120px; font-size: 12px; padding: 3px 6px; }
.notetxt { font-size: 12px; cursor: pointer; border-bottom: 1px dotted var(--muted); background: transparent; border-top: 0; border-left: 0; border-right: 0; border-radius: 0; padding: 0; text-align: left; }
details summary { cursor: pointer; color: var(--muted); font-size: 12px; }
.shelves { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 8px 12px 6px; margin: 0 0 14px; }
.shelves .cap { margin-bottom: 4px; }
.shelves th { position: static; box-shadow: none; background: transparent; font-size: 12px; color: var(--muted); font-weight: 600; white-space: nowrap; }
.shelves td, .shelves th { padding: 4px 14px 4px 0; }
.shelves tbody tr:last-child td { border-bottom: 0; }
.shelves tr.sel td { background: var(--hover); }
.shelves td.skl { font-size: 12px; color: var(--muted); width: 40%; max-width: 0; }
.shelves .skl-line { display: flex; align-items: baseline; gap: 6px; overflow: hidden; white-space: nowrap; }
.shelves .skl-text { flex: none; }
.shelves .skl-open { white-space: normal; overflow-wrap: anywhere; }
.shelves button.lk { flex: none; }
.group { background: var(--card); border: 1px solid var(--line); border-radius: 8px; margin-bottom: 12px; }
.group h3 { margin: 0; padding: 8px 12px; font-size: 13px; border-bottom: 1px solid var(--line); display: flex; gap: 8px; align-items: center; }
.group h3 .small { font-weight: 400; }
.group ul { margin: 0; padding: 6px 12px 8px 30px; }
.group li { margin: 5px 0; }
.group.pass > summary { padding: 8px 12px; font-size: 13px; }
.group.pass > .inner { padding: 0 12px 4px; }
.group .more { padding: 0 12px 8px 30px; }
.pill { font-size: 11px; padding: 0 6px; border-radius: 9px; color: var(--on-color); }
.pill.problem { background: var(--block); } .pill.note { background: var(--library); } .pill.ok { background: var(--pass); }
.empty { padding: 28px 8px; text-align: center; color: var(--muted); }
"""

DASHBOARD_BOUNCE = (
    '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
    '<meta name="referrer" content="no-referrer"><title>skillm dashboard</title>'
    "</head><body><p>Forbidden: this address needs the token skillm printed.</p>\n"
    '<script nonce="__NONCE__">\n'
    "try {\n"
    "  const kept = sessionStorage.getItem('skillm-token');\n"
    "  if (kept) location.replace('/?token=' + encodeURIComponent(kept));\n"
    "} catch (_) { /* storage is blocked: the printed address is the way in */ }\n"
    "</script></body></html>\n"
)

DASHBOARD_PAGE = (
    "<!doctype html>\n"
    '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    '<meta name="referrer" content="no-referrer">\n'
    "<title>skillm dashboard</title>\n"
    '<style nonce="__NONCE__">' + _PAGE_CSS + "</style>\n</head>\n<body>\n"
    '<header id="hdr"><div class="top"><h1>skillm dashboard</h1>'
    '<div class="meta" id="meta"></div>'
    '<button type="button" id="done">Done</button></div>\n'
    '<div class="strip" id="strip"></div>\n'
    '<nav aria-label="Tabs">'
    '<button type="button" class="tab" data-tab="review" aria-current="page">'
    'Review <span class="count" id="c-review"></span></button>'
    '<button type="button" class="tab" data-tab="skills">'
    'Skills <span class="count" id="c-skills"></span></button>'
    '<button type="button" class="tab" data-tab="health">'
    'Health <span class="count" id="c-health"></span></button></nav>'
    "</header>\n"
    '<main id="app"><p id="loading">Loading.</p></main>\n'
    '<script nonce="__NONCE__">' + _PAGE_JS + "</script>\n</body>\n</html>\n"
)
