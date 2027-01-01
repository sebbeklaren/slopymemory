# slopymemory — setup and troubleshooting

You are probably an agent asked to find out why memory is not working. Start here.

## Installing

```bash
git clone <the repository URL> slopymemory && cd slopymemory
./install.sh                      # asks before each step; --yes answers them; --help lists the flags
```

Linux, no root. From the system it needs three tools: `git` (the clone above), `curl` (only to fetch `uv` when it
is not installed), and `ss` from `iproute2` (to find the process on a store's port — `slopymem stop`, `remove`, the
doctor); a minimal image may lack them — the installer stops before downloading anything when `ss` is missing.
Six announced steps, each idempotent — a second run repairs what is missing and leaves what is
right alone: **1** `uv` (installed into `~/.local/bin` only if absent; your shell rc files are never edited) and a
Python 3.13 (`uv python install 3.13` when there is none); **2** the package into a venv at `~/.slopymemory/venv`
from `uv.lock` exactly — the tool check, then the real download size read from the lock (minus what uv already has
cached), printed **before** anything is fetched, and the install refuses below 4 GB free; **3** Postgres
(`slopymem install-postgres`, `--postgres system|embedded` picks); **4** the embedder model, once, about 0.5 GB, at
the pinned revision, into the shared Hugging Face cache (`slopymem install-model`); **5** the launcher registered
in every harness found (`slopymem register --detected`; `--no-harness` skips it); **6** `slopymem doctor`.
`SLOPYMEM_HOME` at install time moves everything (venv, stores, embedded Postgres) elsewhere; from then on the
command and the launcher find that home from the venv they run in (its parent, when it holds the registry), so a
harness needs no variable — only a shell that runs `slopymem` from somewhere else does. The checkout can be
deleted after the install.

Step 3, in full — two paths, verified either way with a scratch database:

- **System Postgres** (probed first; offered when it can provision). A one-time, as-a-superuser setup makes a
  template database pgvector is installed into, and lets the role that runs slopymem create databases from it:
  ```
  sudo -u postgres psql -c 'CREATE DATABASE slopymem_template' -c 'ALTER DATABASE slopymem_template IS_TEMPLATE true'
  sudo -u postgres psql -d slopymem_template -c 'CREATE EXTENSION vector'
  sudo -u postgres psql -c 'ALTER ROLE <user> CREATEDB;'
  ```
  Every store after that gets its own database on this Postgres, no further superuser steps.
- **Embedded Postgres** (used when the system one can't provision, or when asked for). A PostgreSQL + pgvector
  build from the `embedded-postgres` wheel, about 15 MB, living entirely under `~/.slopymemory/pg`, started on
  demand, reachable only over its own unix socket — nothing on the network, nothing shared with any system
  Postgres. (Linux; on Windows it is a password on `127.0.0.1`, see "Windows".)

`slopymem uninstall` lists what it will remove — the venv (stopping the embedded Postgres first, whose binaries
live there; its data stays), the registrations (each harness's own remove command, on the entry whose command is
our launcher — whatever it is named; a foreign entry called `memory` is never touched), the offer line (only where
present), the logs, the registry — and asks twice. The stores and the embedded Postgres are **kept** unless `--data`, which drops every store's
database through its own backend and deletes `stores/` and `pg/` after a third question that lists the store
names and is never answered by `--yes`. With `--data` no store is removed, and the venv stays, when one of them cannot be stopped
or locked; the message names it. `--yes` without `--data` is refused: the data left behind must be seen.

## Windows

**Supported:** Claude Code (2.1.139 or later) on Windows 10/11 x64, with Windows PowerShell 5.1 or PowerShell 7. No
admin rights and no Git. Everything lands under `%USERPROFILE%\.slopymemory` (or `SLOPYMEM_HOME`), except the
`slopymem.cmd` command file, the edits to your harness's own config (the MCP registration, the session-start hook and
the offer line), the model in the shared Hugging Face cache, uv's package cache, and uv and Python 3.13 when they were
missing.

In PowerShell (the README's "Windows" section has these lines with the URL filled in):

```powershell
irm <raw URL of install.ps1 at the release tag> | iex
& ([scriptblock]::Create((irm <raw URL of install.ps1 at the release tag>))) -Yes
powershell -ExecutionPolicy Bypass -File install.ps1 -Yes
```

The first line is for a person (it asks); the second and third are for an agent, without and with a downloaded file.
`-Plan -Json` in either of those changes nothing. The flags are listed in the first lines of `install.ps1`. The script
changes neither your PATH nor the machine's, and no execution policy.

**The `slopymem` command** is `%USERPROFILE%\.local\bin\slopymem.cmd` (under `%XDG_BIN_HOME%` when that is set). It
works by name only when that folder is on your PATH, and the install does not add it. To add it: Settings, "Edit
environment variables for your account", Path, New, `%USERPROFILE%\.local\bin`, then open a new terminal. Without it,
run `%USERPROFILE%\.slopymemory\venv\Scripts\slopymem.exe`. The Linux paths elsewhere in this file read here as:
`~` is `%USERPROFILE%`, and the venv's programs are in `venv\Scripts`, not `venv/bin`.

**Claude Code older than 2.1.139** does not run the session-start hook as written: every session start reports a failed
hook. `slopymem doctor` warns; update with `claude update`.

**Not yet:**

- **Codex on Windows** comes in a later release. The installer does not register it, and `slopymem doctor` notes it
  without failing.
- **Automatic updates**, the daily version check and `slopymem update`, which answers that they come in a later
  release. To move to a newer release: close your harness
  sessions, `slopymem stop <name>` each store, and run that release's `install.ps1`. A second run keeps the stores. This has not been tried from one release to
  the next.
- **A finished uninstall.** `slopymem uninstall` is not finished for Windows and has not been tried on a real install. It leaves the code folder
  `%USERPROFILE%\.slopymemory\src`, and it may report files in `venv` that it could not remove, since it runs from
  there. Delete `src` and `venv` by hand afterwards. Do not delete the whole folder unless you also want your memories
  gone: without `--data` the stores, `pg`, `pg-password` and `pg-port` are kept, as on Linux.

**Servers that outlive the session.** On Windows a store's server and the embedded Postgres are started by per-user
Scheduled Tasks, so they keep running when the session that started them ends. They are in the Task Scheduler folder
`\slopymemory\`, one per store and one for Postgres, named after a tag of the home's path. They run as you, only while
you are logged on, with no password kept, no admin rights and no console window. Each is made (or updated) when its
server starts. `slopymem doctor` warns when one is missing or broken, and `slopymem start <store>` makes it again (the
store's and Postgres's), also while they run, without restarting them. `slopymem remove <store>` removes that store's
task, uninstall all of them. If a task cannot be used, the server is started directly and the log says why: a store's in
`logs\<store>.log`, Postgres's in `pg\log`, both in the home. It may then end with the session, and starts again at the
next one (Postgres recovers; committed saves are kept). The usual cause is a login over SSH alone: such a task runs only
while you are logged on at the desktop.

On Windows a server gets only part of your environment, because its task is handed it in a file (yours alone, deleted as
soon as it is read); a direct start passes the same part. It is the system's variables, proxy and certificate settings, and those of slopymemory (`AM_`,
`SLOPYMEM_`), Postgres (`PG`), Python, the model cache (`HF_`) and the numeric libraries. API keys stay
out, also when such a name holds TOKEN, KEY, SECRET, PASSWORD or PASSPHRASE (libpq's `PGPASSWORD` and `PGSSLKEY` are passed).
To pass on more, name them in `SLOPYMEM_SERVER_ENV`, separated by commas, or set them in the store's `store.toml`
under `[env]`.

A home you moved or deleted by hand leaves its tasks behind. They do nothing, since nothing runs them; delete them in the
Task Scheduler, or with `schtasks /Delete /TN "\slopymemory\<name>" /F`.

**Stopping.** On Windows a store is stopped at once; a save in progress is finished on the next start.

**Long paths.** With `LongPathsEnabled` off (the Windows default), the install stops at its plan when one of the folders
it fills has too long a path: the venv (at most 95 characters; move it with `SLOPYMEM_HOME`, e.g.
`$env:SLOPYMEM_HOME = 'C:\slopymemory'`), uv's cache (at most 77; `UV_CACHE_DIR`) or the Hugging Face folder (at most 67;
`HF_HOME`). The plan names the folder. Or have `LongPathsEnabled = 1` set under
`HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`, which needs admin rights. The default folders are well within the
limits for an ordinary user name.

**Who can reach a store.** The embedded Postgres listens on `127.0.0.1` only and takes a generated password
(`scram-sha-256`), kept in `pg-password` in the home. Before that file is written, the home folder is cut off from the
permissions of the folders above it and given to your account. Under your user profile, SYSTEM and Administrators keep
access, as on any profile folder. A store's own server port asks for no password (on Linux too): any program on the
same machine can talk to it. A per-install token comes in a later release. If something else holds a store's port,
`slopymem stop` leaves it alone. For your own programs and a server of another slopymemory home it says that the port is held
by a process "which is not this store's server". On Linux another user's program cannot be looked up: if it answers HTTP, `stop`
says "answers but no owning process found (a process of another user?)"; if not, it says that the store was not running.

## The pieces

- **slopymem-mcp** — the launcher your harness starts in the project directory. It looks the directory up in
  the registry, starts that store's server if it is down, waits, and forwards your MCP calls to it.
  A harness that starts it somewhere else (a sandbox folder of its own) names the project with
  `slopymem-mcp --project /absolute/path/to/project`; that folder is then looked up instead, file anchors are
  relative to it, and `memory_init` creates the store for it. A relative, missing or non-folder value is refused on
  every call, never replaced by the start folder.
- **a store** — one project's memory: a Postgres database and a state directory `~/.slopymemory/stores/<name>/`.
  The database is on the **system** Postgres (peer auth) or on the **embedded** one — a PostgreSQL 18 + pgvector
  cluster from the `embedded-postgres` wheel under `~/.slopymemory/pg`, started on demand before the store's server,
  reachable only over its unix socket (no TCP port; on Windows `127.0.0.1` with a password, see "Windows"), log at
  `~/.slopymemory/pg/log`. `store.toml` says which
  (`postgres = "system" | "embedded"`); `slopymem init --postgres …` chooses for a new store.
- **the registry** — `~/.slopymemory/registry.toml`: directory prefix → store name. Longest prefix wins.
- **the server** — one process per store, on `127.0.0.1:<port>` (`store.toml`), log at `~/.slopymemory/logs/<name>.log`.
- **slopymem** — the command (`~/.slopymemory/venv/bin/slopymem`; the installer offers a link to it in `~/.local/bin`,
  or `$XDG_BIN_HOME`, so that `slopymem` works by name — later `slopymem link-command`; it never edits a shell rc file
  and never replaces a `slopymem` there that is not its own): `init`, `link`, `unlink`, `list`, `start`, `stop`, `doctor`, `scan-store`, `register`, `remove`;
  the installer's `install-postgres`, `install-model`; `uninstall`.
- **the model** — `nomic-embed-text-v1.5` at ONE pinned revision (`AM_EMBED_REVISION`), and the code repository its
  classes come from (`nomic-bert-2048`) at its own pin (`AM_EMBED_CODE_REVISION`), both in `~/.cache/huggingface/hub`.
  A server loads the embedder from exactly those two snapshot directories — no network, no `refs/main`; without them
  it does not start, and says which `slopymem install-model` fetches. Every stored coordinate was embedded with that
  snapshot; a different one is a migration, not a setting.

## One server per store

A store's server holds the file `server.lock` in the store's folder (an adopted store: beside its buffer file) for as long
as it runs. The system releases it when the server ends, however it ends, so a crash leaves nothing to clean up. Do not
delete the file while a server runs: a second one could then start beside it.

- **"is still starting or ending after 60s":** a server of the store was there and did not come up in time, and no second one
  was started. Try again. If it stays, read `~/.slopymemory/logs/<store>.log`, then `slopymem stop <store>` and `start`.
- **"another server of this store is running or starting"** in the log: a second server found the store taken and ended without
  touching it. Nothing to do.
- **"it is still finishing"** from `slopymem stop`: the server was asked to stop and is completing a call or the work of its
  start. Run `slopymem stop` again a little later. On Windows a server is ended at once instead.
- **"which process it is cannot be told"** from `slopymem stop`: a server holds the lock, but the process named in the file is
  not known to be this store's, so nothing was stopped. Closing sessions does not end it. If you changed the port or a path
  in `store.toml` while the server ran, put the old value back, run `slopymem stop`, and change it again afterwards. Otherwise
  look at the process whose number the message gives (Linux: `ps -fp <pid>`; Windows: Task Manager, "Details"): if its command
  is `agent_memory.mcp.server` and it is not another store's server, end it there (Linux: `kill <pid>`). If that number is some
  other program, find the server itself: on Linux `lsof <the lock file>` names the process that holds it.
- **The first start after an update from 0.7.1 or older:** those servers do not hold the lock. One that is still starting is
  found in the list of processes instead, and waited for in the same way.
- **Changing a store's paths or port in its `store.toml`:** stop the store first. Afterwards `slopymem stop` no longer takes the
  running server for this store's.
- **"is served by pid …, which is not this store's server"**, from a tool's reply or `slopymem start`: another program answers on the
  store's port, most often a store of a second slopymemory home (each home gives out ports from 8780 up). The session was not
  connected to it, so nothing was read or written there. End that process, or set another `port` in this store's `store.toml`.
  The same message comes when you changed the store's paths while its server ran: put them back and run `slopymem stop`.
  When the process cannot be looked up (another user's, or `ss` is missing), it is taken for this store's server, and the
  store's log says so.
- **"the saves buffered before the first fit: …"** in the log: a new store keeps its first saves in a file until there are enough
  to compute their positions. At each start the server compares that file with the database, and finishes what an earlier
  server was ended in the middle of. The line says what it found and did. Nothing to do.
- **"a line cut off while it was written is left out"** in the log: one of those first saves was not written whole. When the line
  says that it is still in `held/`, nothing is lost. Otherwise search for the memory id it names in the store's call log
  (`mcp_invocations.jsonl` in the store's folder): it has the text of every save that was answered. Save that text again.
- **"this looks like another database"** (the log, `slopymem list`, the doctor, or a tool's reply): the store's files show that it has
  been in use, but its database holds no memory, so the server changed nothing and does not serve the store. Check which
  database the store uses (`database`, or `DATABASE_URL` under `[env]`, in `store.toml`) and whether it was emptied or is
  waiting to be restored from a backup. If the empty database is right, move the buffer file and `projector.pkl` out of the
  store's folder; keep the buffer file, it holds the only copy of the saves in it. Saves made meanwhile wait in `held/`.

## The three questions, in order

1. **Does this directory resolve to a store?** `slopymem list` — the directory must appear under a store. If not:
   the tools you see are only `memory_init`; run `slopymem init` (asks first) or `slopymem link <store>`. `init`
   refuses the home directory, `/`, and any directory above an already-linked project — start the harness IN the
   project (a desktop app's non-project modes have no project directory; that is expected). After `memory_init` the
   memory tools appear in the same session in a harness that follows tool-list changes (Claude Code does, from 0.6.6);
   one that does not shows them after a restart. In Claude Code, a session started in a folder without a store also
   prints one line saying so, once per folder: the session-start hook `slopymem register` adds to
   `~/.claude/settings.json` (it asks first; `slopymem uninstall` removes it; folders already told are listed in
   `~/.slopymemory/noticed`).
2. **Is the store's server up?** `slopymem list` shows `up`/`down`. Down: `slopymem start <store>`; then read
   `~/.slopymemory/logs/<store>.log` if it stays down.
3. **Is the launcher registered in this harness?** Claude Code: `claude mcp list`; Codex: `codex mcp list` — it is
   listed as `slopymemory`. Missing: `slopymem register`. An older install registered it as `memory`; a re-run of
   `slopymem register` offers the rename (the tool names change with it, so update any `mcp__memory__` allowlists).

Then run `slopymem doctor`. Every failing line ends with the anchor of the section below that explains it.

## harness-memory

A harness (Claude Code, Codex) usually has its own file-based memory too, separate from slopymemory. `slopymem
harness-memory off` switches that OWN file memory off — at **user scope**, so it affects **every project** on this
machine, not only the one you ran it from. A project that has no slopymemory store then has **no memory at all**
in that harness until you set one up, and if slopymemory itself is ever unavailable there is no fallback memory
either — the harness's own memory is the thing that would otherwise have covered that gap. The memory files
themselves are kept; nothing is deleted.

`slopymem harness-memory on` brings it back exactly as it was — byte-for-byte where nothing else changed the file
meanwhile. If the setting was changed by something else after slopymemory switched it off (the harness itself, or
you, by hand), `on` asks whether to restore the earlier value or keep the current one; this question is never
answered by `--yes` — it is read from the terminal every time. `slopymem harness-memory status` shows the current
state per harness: `on`, `off (slopymemory)`, `off (not by slopymemory)`, `on (changed since slopymemory
switched it off)`, or `unknown (<reason>)` (Codex, when its own state can't be read right now). Run either verb
with `--harness claude-code|codex` to target one harness; without it, every detected harness that has a switch is
targeted. `slopymem uninstall` restores any harness slopymemory switched off before it removes anything else, so a
record never outlives the install.

To undo it by hand instead: for Claude Code, remove `autoMemoryEnabled` from `~/.claude/settings.json` (or set it
to `true`); for Codex, run `codex features enable memories`.

## Automatic updates

After a session ends, slopymemory can update itself. The install asks once (`install.sh --no-auto-update` answers no;
later `slopymem update --auto-update on|off`). `--no-update-check` turns it off too: it needs the daily check to
know a release is out.

- **When:** once no session is open. A session that starts while a newer release is known leaves one small waiting
  process that runs the update when the last session ends. The newest release tag only (`v<x.y.z>`), fast-forward
  only. A clone with local changes or its own commits is left alone, and so is a release
  whose CHANGELOG section starts with `Manual update:`; take that one yourself with `slopymem update`.
- **What it never does:** add anything new to another program (no new harness registration, hook, offer line or
  PATH link; new offers wait for a manual `slopymem update`). Nothing runs on a timer or as a daemon.
- **Backups:** before a store's server first runs on another version, newer or older, its database is dumped to
  `~/.slopymemory/backups/<store>/<version>-<UTC time>.dump`, named by the version that last ran on the data. A backup
  never replaces another; the newest 3 are kept. A failed dump leaves that store stopped, with the reason told.
  The first call of the session waits for the dump: 17 s for a 207 MB database (about 12 MB/s, measured). It may take
  600 s, enough for roughly 7 GB at that speed. A larger store is refused until you give it longer, once per change of
  version: `SLOPYMEM_BACKUP_TIMEOUT=3600 slopymem start <name>` (PowerShell: `$env:SLOPYMEM_BACKUP_TIMEOUT=3600` first).
  `slopymem remove` and `slopymem uninstall --data` leave the backups in place, and they hold the memories.
- **Going back to 0.7.0 or older after a failed update:** if `slopymem start <name>` does not report the store up, stop
  and start it again until it does. Otherwise the next update may make no backup.
- **Going back to 0.7.1 or older from a newer version:** first start each store once on the newer version, then stop it with
  `slopymem stop <name>` (Windows: when no session is open). If a server was ended in the middle of its first fit, that start
  finishes the work; the older version would place those memories twice, or refuse to start.
- **Told once:** the result is shown to you at the next session start and to the agent in its first tool reply. The
  log is `~/.slopymemory/logs/update.log`; `slopymem update --notes` shows what the last update changed.
- **Restore a backup:** `slopymem stop <name>`, then
  `pg_restore --clean --if-exists -d <the store's DATABASE_URL> <file>`, then `slopymem start <name>`.

## unattended

In an interactive session the harness asks once before it uses a memory tool. Run without a person there
(`claude -p`, `codex exec`, a script), nothing can answer, and the call is refused. Pre-approve the server:

- Claude Code: `claude -p "..." --allowedTools mcp__slopymemory` (or the same rule under `permissions.allow` in
  its settings).
- Codex: `default_tools_approval_mode = "approve"` under `[mcp_servers.slopymemory]` in its `config.toml`.

## integrating

How a harness, an editor plugin or any other program offers slopymemory to its user. Everything here is read-only;
nothing starts a server or changes a file. The JSON shapes carry `"schema": 1`; a field is only added within a schema,
never renamed or removed.

**Is it installed?** Look for `~/.slopymemory/venv/bin/slopymem` (or `$SLOPYMEM_HOME/venv/bin/slopymem` when that is
set), then `slopymem` on `PATH`. Neither there means not installed.

**Version, launcher, and the store for a folder:** `slopymem status --json --project /absolute/path/to/project`

```
{"schema": 1, "version": "0.6.5", "launcher": "/…/.slopymemory/venv/bin/slopymem-mcp", "home": "/…/.slopymemory",
 "project": {"path": "/…/project", "store": "project", "running": false}}
```

`update` (from 0.6.8) is `{"latest": <newest version the daily check saw, or null>, "auto": <automatic updates on>,
"last": <the last automatic run's result, or null>}`, read from local files; a program can show "update available".

`store` is `null` when the folder has no store yet: start the launcher and the agent is offered `memory_init`. The
folder is matched exactly as the launcher matches it (a subfolder of a linked project gets that project's store).
`running` says whether the store's server is up now; the launcher starts it on first use either way. Without
`--project` the current folder is used. A relative or missing `--project` exits 2 with the reason; a registry that
does not read exits 1 with its message.

**Starting the launcher:** `<launcher> --project /absolute/path/to/project` (from 0.6.3), for a harness that starts
its MCP servers somewhere other than the project folder.

**When the tools change:** in a folder without a store the launcher offers `memory_init` alone, and its instructions
open with a notice that memory is off there. After `memory_init` it announces the new tool list: as
`notifications/tools/list_changed` to a handshake-era client, and on a `subscriptions/listen` stream (filter
`toolsListChanged`) to a client on the listen-era protocol (from 0.6.6). Refetch `tools/list` when it arrives.

**Telling the user at session start:** `slopymem session-notice` reads a hook's JSON on stdin (`cwd`; the current
folder when absent) and prints, for a folder with no store, one JSON object with `systemMessage` (a line for the user)
and `hookSpecificOutput.additionalContext` (the notice for the agent); anywhere else, and for a folder already told,
nothing. It exits 0 always and starts nothing. Claude Code runs it as a `SessionStart` hook; another harness can run it
the same way.

**What an install would do:** `./install.sh --plan --json` in a clone changes nothing and prints one object: `writes`
(every folder it would write to), `postgres` (which one and where), `harnesses` (each detected harness: its
`config` file, its `instructions_file`, its `session_hook_file` (or null), whether it is `registered`, and the exact `changes` — every command it would
run, including a rename of an older registration, the line it would add or replace, and the session-start hook), `downloads` (what, and
`bytes` when known; `bytes_complete` is false when a package index publishes no size), `update_check` (what the daily
check sends, and the flag that turns it off), `command_link` (`path`, `target`, `state`: absent | present | stale | foreign | blocked, and `on_path`),
`free_bytes_needed` and `free_bytes`, and `blockers` (why the install
would stop). It writes nothing and runs no installer, but it may ask the package indexes for wheel sizes the lock does
not carry. The same flags as the install
(`--postgres`, `--no-harness`, `--no-update-check`) change the plan the same way. `./install.sh --yes` with those
flags then runs it with nobody answering.

## Checks (generated from `slopymemory.checks` — do not edit below this line)

## python

**Symptom:** the command or the launcher fails to start, or finds no stores where they were installed

**Verifies:** Python 3.13+ and the venv interpreter exist; which home is in use and why — SLOPYMEM_HOME when set, else the parent of the venv this interpreter runs from when that is a slopymemory home (~/.slopymemory itself, or it holds a registry or a stores dir), else ~/.slopymemory. The launcher a harness starts has no SLOPYMEM_HOME, so an install put elsewhere is found by that layout, not by the variable

**See for yourself:**

```bash
ls ~/.slopymemory/venv/bin/python; python3 --version; echo ${SLOPYMEM_HOME:-unset}
```

**Fix:** re-run the installer or the dev install script; to use an install elsewhere from a shell, export SLOPYMEM_HOME=<that home>

## package

**Symptom:** import errors on start

**Verifies:** slopymemory and the substrate are installed in the venv

**See for yourself:**

```bash
~/.slopymemory/venv/bin/python -c 'import slopymemory, agent_memory'
```

**Fix:** re-run the install

## postgres

**Symptom:** init fails or a server dies on start

**Verifies:** each backend in use: the embedded Postgres under ~/.slopymemory/pg (running or not — the doctor never starts it; pgvector; data size) when its data dir exists or a store is on it; the system Postgres (reachable, pgvector, template/superuser/CREATEDB) when a store is on it or nothing exists yet; one database per store on its own backend. A store whose backend is unreachable fails, by name. `slopymem init --postgres system|embedded` picks; the default is embedded when ~/.slopymemory/pg exists, else system if it can provision, else embedded

**See for yourself:**

```bash
slopymem list; ls ~/.slopymemory/pg; tail ~/.slopymemory/pg/log; psql -d postgres -Atc "select 1 from pg_available_extensions where name='vector'"
```

**Fix:** embedded: read ~/.slopymemory/pg/log, re-run the install if the wheel is missing; to stop it manually (no `slopymem stop` verb for it yet): ~/.slopymemory/venv/lib/python3.13/site-packages/embedded_postgres/pginstall/bin/pg_ctl -D ~/.slopymemory/pg -m fast stop; system: install pgvector / the template; a missing database: `slopymem init` or adopt with `link`. On Windows, for a program path with a letter outside ASCII: PostgreSQL's initdb fails on such a path (PostgreSQL bug #16926), so slopymemory starts its programs by the folder's short (8.3) path; on a volume that keeps no 8.3 names, set SLOPYMEM_HOME to a folder whose path is plain ASCII (e.g. C:\slopymemory), and run install.ps1 again. The embedded cluster there listens on 127.0.0.1 with the password in the home's pg-password; see "Windows" above

## model

**Symptom:** no server starts (online or offline), or every retrieval comes back subtly wrong

**Verifies:** the two snapshot DIRECTORIES the embedder loads from, and nothing else, are in the Hugging Face cache with their files: nomic-embed-text-v1.5 at the pinned revision the stores' coordinates were embedded with (AM_EMBED_REVISION) and its code repository (nomic-bert-2048, whose classes the model uses) at its own pin (AM_EMBED_CODE_REVISION); then the embedder's own offline resolution of both, the way a server starts (the hub's view of a complete snapshot is its cached tree listing, not the doctor's file list). No refs/main and no network are involved in a start; `slopymem install-model` fetches exactly those two. Another snapshot of the same model fails: changing the model is a migration (re-embed every store), not a config edit

**See for yourself:**

```bash
ls ~/.cache/huggingface/hub/models--nomic-ai--nomic-embed-text-v1.5/snapshots ~/.cache/huggingface/hub/models--nomic-ai--nomic-bert-2048/snapshots
```

**Fix:** slopymem install-model (once, about 0.5 GB, needs the network)

## registry

**Symptom:** a directory resolves to the wrong store, or two stores collide

**Verifies:** registry parses; every linked store exists; no two stores share a port or database

**See for yourself:**

```bash
cat ~/.slopymemory/registry.toml; slopymem list
```

**Fix:** slopymem unlink / link; fix the port in store.toml

## servers

**Symptom:** tools hang or the launcher reports 'no server answering'

**Verifies:** each store's server answers HTTP on its port; on Windows also that the Scheduled Task which starts it (and the one for the embedded Postgres) is there and runs this install's pythonw.exe (a missing or broken one is a WARN: the next start falls back to a direct start, which may end with the session)

**See for yourself:**

```bash
slopymem list; ss -ltnp | grep 87
```

**Fix:** slopymem start <store> (on Windows it also recreates a missing or broken Scheduled Task, the store's and Postgres's, also while they run); read ~/.slopymemory/logs/<store>.log; a server that is still starting, ending or finishing, or a lock file: "One server per store" above

## harnesses

**Symptom:** the agent has no memory tools

**Verifies:** each detected harness has slopymem-mcp registered at user scope; also reports when a harness's own file memory was switched off by `slopymem harness-memory off` — see SETUP.md#harness-memory

**See for yourself:**

```bash
claude mcp list; codex mcp list
```

**Fix:** slopymem register; `slopymem harness-memory on` to bring a harness's own file memory back

## space

**Symptom:** disk is filling

**Verifies:** store data (state dirs, logs, and the files each store's env names — adopted stores keep theirs elsewhere) and free disk space under ~/.slopymemory; the venv is measured separately

**See for yourself:**

```bash
du -sh ~/.slopymemory; df -h ~
```

**Fix:** slopymem list shows per-store sizes; remove a store you no longer want

## logs

**Symptom:** something failed and nobody knows what

**Verifies:** the last error line of each server log (tail of the last 64 KB); error lines are reported, not failed; an unreadable log fails

**See for yourself:**

```bash
tail -50 ~/.slopymemory/logs/<store>.log
```

**Fix:** read the line; the error names its anchor

## secrets

**Symptom:** an agent tried to save a key or password

**Verifies:** refused saves per store from the invocation logs (count, kinds, first/last time; the texts were never logged); existing stores can be scanned with `slopymem scan-store <name>`, which reports and never deletes

**See for yourself:**

```bash
slopymem scan-store <name>
```

**Fix:** remove the memory by hand; tell the agent to save where the secret lives

## held

**Symptom:** a save answered `held`, or a retrieval says saves are not searchable yet

**Verifies:** per store, from its files only: saves waiting in held/ for the database, saves in held-failed/ with their errors, and the database state the server last recorded

**See for yourself:**

```bash
ls ~/.slopymemory/stores/*/held ~/.slopymemory/stores/*/held-failed
```

**Fix:** start Postgres (SETUP.md#postgres); held saves are written on the next tool call. A record in held-failed/ is kept with its error: fix the cause, then move the file back into held/. When a reply or the server's log says that a *file* of the store cannot be read or written, the database is not the cause: look for a full disk, the rights on the store's folder, or a program that keeps the file open (Windows: a virus scanner or a backup). Nothing is lost meanwhile: a save stays in held/ until it is on disk elsewhere, and every call tries again. A server that cannot read its files at the start ends; start it again afterwards

## placed-twice

**Symptom:** some memories weigh more in a search than they should

**Verifies:** per store whose database answers: memories placed more than once in the semantic space, which a server ended during its first fit could leave before 0.7.2 (a WARN with the count)

**See for yourself:**

```bash
slopymem doctor
```

**Fix:** nothing is lost and no text is stored twice; no command repairs it yet, and new ones are not made. Keep the count and report it: slopymem doctor --report

## update

**Symptom:** `slopymem update` is suggested, or the version seems old

**Verifies:** the installed version, whether the daily check and automatic updates are on, the last automatic run, and the newest version it last saw — from ~/.slopymemory/install.toml and update-check.json, no network

**See for yourself:**

```bash
slopymem update --check on; cat ~/.slopymemory/update-check.json
```

**Fix:** run `slopymem update` (`--auto-update off` stops the automatic ones; the log is ~/.slopymemory/logs/update.log, see "Automatic updates" above); without an install record: `git pull` in your clone, then `./install.sh`

## local-paths

**Symptom:** a leak of the author's machine into the package

**Verifies:** no file of the two installed packages (slopymemory and agent_memory) contains a home path (/home/<user>, /Users/<user>) or a private mailbox; a hit names the file and the shape

**See for yourself:**

```bash
grep -rE '/home/[A-Za-z]|/Users/[A-Za-z]|@(gmail|outlook|hotmail|yahoo|icloud|proton)' ~/.slopymemory/venv/lib/python3.13/site-packages/slopymemory ~/.slopymemory/venv/lib/python3.13/site-packages/agent_memory
```

**Fix:** report it — the repository's scanner missed it
