# OpenBot Token Monitor

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/jaybuild)

A local, single-file dashboard for [OpenBot](https://openbot.run):
see what is spending tokens, which background processes are running, what
files your agents created, and which keys and skills are saved — then stop
or restart anything with one click.

**Everything stays on your machine.** The dashboard is served on
localhost (loopback) only, runs on the Python standard library (no pip installs),
and never renders key values.

🔗 **[Live demo with sample data](https://jasonwmy.github.io/openbot-token-monitor/)**
(static page, all numbers and names fabricated — see [`docs/index.html`](docs/index.html))

## What you get

| Tab | Shows |
|---|---|
| **Monitor** | token spend per agent (24 h / last hour), running processes with PID, uptime, port, kill button — only active work is listed (apps making model calls, agent bots running now labeled with the agent's name) — plus recently-stopped apps with retry, agents, active routines, apps that call models (providers, key names, last call, last run duration), recent routine runs |
| **Files & folders** | every folder/file under your watched roots with created-date, size and size-of-folder rollups; `.command` launchers with a Run button; `.html` pages with an Open button (opens in your browser); Open buttons that only work inside watch roots |
| **Keys & skills** | saved API-key names grouped across agent vaults (values are never read or shown), where each copy lives, delete per copy; custom model providers; local skills with their descriptions |
| **Backup & sync** | one click packs all conversations (SQLite), agent files and saved API keys into one zip; download it, move it to another PC (Dropbox/Drive work), and merge there — the merge is add-only, so nothing already on the other PC is ever overwritten. Works macOS ⇄ Windows |

## How it works

```
Token Monitor.command  macOS: double-click — starts the server if needed and opens the dashboard
Token Monitor.bat      Windows: double-click — same (server runs in a minimized window)
app/monitor_watch.py   collects everything (OpenBot SQLite DB, ps/lsof, filesystem)
                       → HOT only when a live process is calling a model;
                         WARM = idle token totals; KILL lines after kills
app/monitor_server.py  serves the live dashboard on localhost:8799
                       → POST /api/kill · /api/start · /api/open · /api/delkey
app/backup_sync.py     backup & sync engine (export zip / add-only import)
                       → CLI: python3 app/backup_sync.py export|import
config.json            your apps, watch roots, port (not committed — see config.example.json)
data/                  runtime state and generated pages (not committed)
docs/index.html        static demo with fake data
```

No schedule is needed: the launchers run a collection pass at launch and
every dashboard page you open refreshes the data live. HOT is only ever
generated when a live process with a PID is running and calling a model —
idle token spend never alarms, so there is nothing noisy to filter later.

<details>
<summary>Optional: chat alerts via an OpenBot routine</summary>

If you want spend alerts in chat (a script cannot send messages), create a
routine that runs `python3 /path/to/token-monitor/app/monitor_watch.py`
hourly and follows its output: HOT lines → report the running app/PID and
ask before stopping those PIDs; anything else → stay silent.

</details>

## Quick start

Requirements: macOS or Windows, Python 3.9+ on PATH. OpenBot installed for
agent/routine/token data (process and file tabs still work without it).

**macOS** — clone, then double-click **`Token Monitor.command`**
(first time only: `chmod +x "Token Monitor.command"`):

**Windows** — clone, then double-click **`Token Monitor.bat`** (Windows 10+).

Both scripts, on every launch: create `config.json` from the example if it
is missing, run one collection pass, start the server if it isn't already
running, and open `http://localhost:8799` in your browser.

<details>
<summary>Manual steps (what the launchers do)</summary>

```bash
git clone https://github.com/jasonwmy/openbot-token-monitor.git
cd openbot-token-monitor
cp config.example.json config.json
# edit config.json: add your apps (label → folder, optional start command)
python3 app/monitor_watch.py                 # one collection run, writes data/
python3 app/monitor_server.py &              # serve http://localhost:8799
open http://localhost:8799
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
| `export_include_keys` | backup zips include saved API keys (default `true`) — set `false` for key-free backups |
| `export_cap_mb` | backup size cap for agent files in MB (default 3000; the SQLite database is always included) |
| `openbot_data_dir` | folder holding `openbot.db` + `agent-api-keys` — auto-detected on macOS/Windows, set only if detection fails |
| `home_openbot_dir` | the OpenBot folder (Agents, Shared) — default `~/OpenBot` on every OS |

## Backup & sync between computers

1. On this PC: Monitor tab → **Create backup (.zip)** → **Download backup**.
2. Move the zip to the other computer (upload to your Dropbox/Drive and download there, or any private file share).
3. On the other PC: open the monitor (same launcher), Monitor tab → **Merge a backup into this PC** and pick the zip.

The merge only **adds**: rows are matched by primary key, so chats, agents, routines and usage rows that already exist stay exactly as they are; new ones appear. Files and keys that exist are kept untouched; only missing ones are copied. Search indexes and machine-local queues are skipped and rebuilt/owned by OpenBot itself. OpenBot can stay running during export and merge.

## Privacy & safety notes

- Binds to localhost (loopback) only — not reachable from the network.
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
