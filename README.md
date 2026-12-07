# OpenBot Token Monitor

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/jaybuild)

A local, single-file dashboard for [OpenBot](https://openbot.run):
see what is spending tokens, which background processes are running, what
files your agents created, and which keys and skills are saved — then stop
or restart anything with one click.

**Everything stays on your machine.** The dashboard is served on
`127.0.0.1` only, runs on the Python standard library (no pip installs),
and never renders key values.

🔗 **[Live demo with sample data](https://jasonwmy.github.io/openbot-token-monitor/)**
(static page, all numbers and names fabricated — see [`docs/index.html`](docs/index.html))

## What you get

| Tab | Shows |
|---|---|
| **Monitor** | token spend per agent (24 h / last hour), running local processes with PID, uptime, port, kill button, recently-stopped apps with retry, agents, active routines, apps that call models (providers, key names, last call, last run duration), recent routine runs |
| **Files & folders** | every folder/file under your watched roots with created-date, size and size-of-folder rollups; `.command` launchers with a Run button; Open buttons that only work inside watch roots |
| **Keys & skills** | saved API-key names grouped across agent vaults (values are never read or shown), where each copy lives, delete per copy; custom model providers; local skills with their descriptions |

## How it works

```
Token Monitor.command  macOS: double-click — starts the server if needed and opens the dashboard
Token Monitor.bat      Windows: double-click — same (server runs in a minimized window)
app/monitor_watch.py   collects everything (OpenBot SQLite DB, ps/lsof, filesystem)
                       → prints QUIET / WARM / HOT + KILL lines, writes data/*.html|json
app/monitor_server.py  serves the live dashboard on 127.0.0.1:8799
                       → POST /api/kill · /api/start · /api/open · /api/delkey
config.json            your apps, watch roots, port (not committed — see config.example.json)
data/                  runtime state and generated pages (not committed)
docs/index.html        static demo with fake data
```

No schedule is required to use the dashboard — the launchers run a
collection pass each time you start it. An OpenBot **routine** is optional:
it runs `monitor_watch.py` on a schedule (every hour, or every 10 minutes
while something is spending) and reports alerts in chat — a plain script
cannot send chat messages or ask before killing.

## Quick start

Requirements: macOS or Windows, Python 3.9+ on PATH. OpenBot installed for
agent/routine/token data (process and file tabs still work without it).

**macOS** — clone, then double-click **`Token Monitor.command`**
(first time only: `chmod +x "Token Monitor.command"`):

**Windows** — clone, then double-click **`Token Monitor.bat`** (Windows 10+).

Both scripts, on every launch: create `config.json` from the example if it
is missing, run one collection pass, start the server if it isn't already
running, and open `http://127.0.0.1:8799` in your browser.

<details>
<summary>Manual steps (what the launchers do)</summary>

```bash
git clone https://github.com/jasonwmy/openbot-token-monitor.git
cd openbot-token-monitor
cp config.example.json config.json
# edit config.json: add your apps (label → folder, optional start command)
python3 app/monitor_watch.py                 # one collection run, writes data/
python3 app/monitor_server.py &              # serve http://127.0.0.1:8799
open http://127.0.0.1:8799
```

</details>

Note: Windows support is preview — the server, Files and Keys tabs work,
but process listing, kill/retry and OpenBot data paths are macOS-only
(the collector uses `ps`/`lsof`).

### config.json

| Key | Meaning |
|---|---|
| `port` | dashboard port (default 8799) |
| `watch_agent_id` | your OpenBot agent id — marks it as "self" and lets the watch routine find its next run time |
| `watch_roots` | folders the monitor considers "mine"; processes outside them are ignored, Finder-open is restricted to them |
| `apps` | label → `path`, optional `depth` (file scan), optional `start_argv` or `start_shell` (`{root}` = app folder) used by the Retry button |
| `extra_file_watch` | extra folders listed on the Files tab (`label`, `path`, `depth`) |
| `webhook_url` / `webhook_secret_name` | optional: push kill/delete events to an OpenBot webhook routine; leave empty to log locally only |

### Automate it with an OpenBot routine (optional)

Create a routine that runs, for example, every hour:

```
Run: python3 /path/to/token-monitor/app/monitor_watch.py
Prints HOT / WARM / QUIET lines.
HOT with live process lines (a PID): tell me what is running and show a
confirm card to stop those exact PIDs.
HOT with no live process (only token totals): at most one short line,
never a card — there is nothing to stop.
QUIET: say nothing.
```

and let the routine switch its own schedule to every 10 minutes while
something is spending (HOT) and back to hourly when quiet. Only show the
kill confirmation when something is actually running — token spend by idle
agents alone is not actionable.

## Privacy & safety notes

- Binds to `127.0.0.1` only — not reachable from the network.
- Key **names** are shown; key **values** are never read or rendered.
- Delete-keys only accepts paths inside the OpenBot vault; hidden files are refused.
- Kill only stops PIDs currently listed on the page; OpenBot/opencode/MCP
  helper processes are filtered out.
- `config.json`, `data/` are git-ignored — never commit your real config.

## Files created by the dashboard itself

`data/` holds generated pages (`openbot-monitor*.html|json`), process
history, the kill log and pending webhook events. Delete the folder any
time; it is rebuilt on the next run (process history resets).

## Support

If the monitor saved you tokens, [buy me a coffee](https://ko-fi.com/jaybuild) — it keeps the features coming.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with OpenBot; a community tool.

[![Support JayBuild on Ko-fi](assets/kofi-banner.jpg)](https://ko-fi.com/jaybuild)
