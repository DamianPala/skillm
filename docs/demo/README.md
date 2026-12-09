# Dashboard screenshot demo

The demo creates an isolated home with 25 fictional skills (13 installed, 8 shelved across three topics, and 4 in the library). Six come from two local Git clones with reserved example origins. The scanner stubs provide two passes, one warning, and one block. Two clones' skills remain unscanned. The snapshot also includes two unmanaged listing entries, session logs for Claude Code and Codex, and an Antigravity listing database.

## Build and start the dashboard

From the checkout root on Linux, with the checkout's locked environment already synced:

```bash
demo_root=$(mktemp -d /var/tmp/s27-demo-XXXXXX)
.venv/bin/python docs/demo/make_demo_home.py "$demo_root/fake-home"
"$demo_root/fake-home/bin/demo-skillm" dashboard > "$demo_root/dashboard.log" 2>&1 &
dashboard_pid=$!
until dashboard_url=$(awk '/^skillm dashboard: / {print $3; found=1} END {exit !found}' "$demo_root/dashboard.log"); do
    kill -0 "$dashboard_pid" || { cat "$demo_root/dashboard.log"; break; }
    sleep 0.2
done
```

The launcher sets the demo home and XDG directories, clears the inherited environment, and puts the local stubs first on PATH. The dashboard listens on loopback and requires the token in the printed URL. Each build dates the sample sessions relative to the current UTC day.

## Retake the screenshots

Use `agent-browser` with an installed Chromium. Export `AGENT_BROWSER_EXECUTABLE_PATH` before running these commands if the browser is outside the CLI's default install location. On hosts where Chromium cannot start its sandbox, pass `--args --no-sandbox` on the first `ab` call for this loopback-only demo.

```bash
browser_home="$demo_root/browser"
mkdir -p "$browser_home"/{config,cache,data,state,runtime,tmp}
chmod 700 "$browser_home/runtime"
ab() {
    env -u OPENROUTER_API_KEY HOME="$browser_home" TMPDIR="$browser_home/tmp" \
        XDG_CONFIG_HOME="$browser_home/config" XDG_CACHE_HOME="$browser_home/cache" \
        XDG_DATA_HOME="$browser_home/data" XDG_STATE_HOME="$browser_home/state" \
        XDG_RUNTIME_DIR="$browser_home/runtime" AGENT_BROWSER_NO_VERSION_CHECK=1 \
        agent-browser --session "${demo_root##*/}" --allowed-domains 127.0.0.1 "$@"
}

ab set viewport 1280 887 2
ab set media light
ab open "$dashboard_url" > /dev/null
ab wait --text api-mock
ab click 'tr:has(button[aria-label$=" of api-mock"]) button.lk'
ab fill 'input[aria-label="note for api-mock"]' 'keep for release week'
ab press Tab
ab wait 'button.notetxt'
ab find role button click --name Skill --exact
grid='tr:has(button[aria-label$=" of css-grid-fix"])'
ab click "$grid button[data-t=library]"
ab wait --text undo
ab click "$grid button[data-t=installed]"
ab wait --text "'css-grid-fix' is installed"
ab wait --text undo
ab scroll up 3000
ab mouse move 1260 880
ab screenshot "$demo_root/review-light.png"
ab set media dark
ab screenshot "$demo_root/review-dark.png"

ab set media light
ab set viewport 1280 1280 2
ab click 'button[data-tab=skills]'
ab wait --text db-snapshot
ab select 'select[aria-label=origin]' third-party
ab click 'tr:has(button[aria-label$=" of db-snapshot"]) button[data-t=installed]'
ab wait --text 'Confirm and go on'
ab scroll up 3000
ab mouse move 1260 1276
ab screenshot "$demo_root/skills-light.png"
ab set media dark
ab screenshot "$demo_root/skills-dark.png"
ab set media light

ln -s "$demo_root/fake-home/projects/missing/SKILL.md" "$demo_root/fake-home/.claude/skills/old-publish"
ab set viewport 1280 480 2
ab click 'button[data-tab=health]'
ab wait --text old-publish
ab mouse move 1260 475
ab screenshot "$demo_root/health-light.png"
ab set media dark
ab screenshot "$demo_root/health-dark.png"
ab find role button click --name Done --exact
wait "$dashboard_pid"
ab close
```

Review shows seven full rows, including the saved note and the successful reinstall with Undo. Skills uses extra height to fit all six filtered rows and both open scan panels. Opening the warning reuses the stored result and leaves the confirmation pending.

With Pillow available to `python3`, compress the captures and strip optional metadata:

```bash
python3 - "$demo_root" <<'PY'
from pathlib import Path
import sys

from PIL import Image

root = Path(sys.argv[1])
for name in (f"{tab}-{mode}" for tab in ("review", "skills", "health") for mode in ("light", "dark")):
    with Image.open(root / f"{name}.png") as image:
        path = Path(f"docs/images/dashboard-{name}.png")
        image.convert("RGB").quantize(colors=256, dither=Image.Dither.NONE).save(
            path, optimize=True
        )
        assert path.stat().st_size < 250_000, path
PY
exiftool -all= -overwrite_original docs/images/dashboard-*.png
exiftool -a -G1 -s -PNG:all -ICC_Profile:all -EXIF:all -XMP:all docs/images/dashboard-*.png
```
