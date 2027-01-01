# Changelog

What a user of slopymemory notices, newest first. A release that changes the code the store servers run says so:
restart each running store with `slopymem stop <name>` and `slopymem start <name>`.

## 0.7.3

No restart of your stores is needed: the check is made by new sessions. One tool description is reworded at a store's
next start; nothing else needs a restart.

- A memory that points at a file now says on every retrieve whether that file is unchanged, changed (`stale`) or gone
  (`missing`, also when it cannot be read), in the folder the session runs in. Before, this was said only for files the
  retrieve named, so a memory about a changed or deleted file could look current. Files over 32 MiB, anchors past the
  first 64 files of one answer, and an answer whose check takes longer than 2 seconds are not checked.

## 0.7.2

Restart your stores: `slopymem stop <name>` then `slopymem start <name>` (an automatic update does this for you).

- Fixed: two servers of one store can no longer load at the same time, for example when a session is closed while the
  store starts and another is opened. Before, saves kept on disk while the database was down could be lost without a
  message, the store could refuse to start, or memories could be stored twice. A start now waits for a server that is
  already starting or ending. If that server is neither up nor gone after 60 s, the start fails and names its process.
- Fixed: `slopymem stop` also stops a server that is still starting, and waits until it has ended, not only until it no
  longer answers. A server that is still finishing a long call after 10 s is reported as such (before: "stopped").
  An update gives it 60 s.
- Fixed: `slopymem stop` and `remove` leave a server alone that belongs to another slopymemory home with a store on the
  same port.
- Fixed: `slopymem remove` lets no session start the store while it is being removed. `slopymem uninstall --data`
  removes no store when one of them cannot be stopped; before, it dropped its database under the running server.
- Fixed: a session no longer connects to a store of another slopymemory home that uses the same port. Before, it read and saved
  its memories there. It now says whose the port is, and so does `slopymem doctor`.
- Fixed: a store starts again when one of its first saves holds a line break such as U+2028. Before, the server ended at
  every start after that save; the memories were still on disk.
- Fixed: a server that is ended while it places a new store's first memories (on Windows `slopymem stop` does that) no longer
  leaves a store that refuses to start, or that has these memories placed twice. The next start finishes the work. A store
  that 0.7.1 or older left refusing to start this way starts again.
- Fixed: when a file of the store cannot be written for a moment (Windows: a virus scanner or a backup has it open), waiting
  saves stay in `held/` until they are on disk elsewhere; none is moved to `held-failed/`. The reply says that it is a file,
  not the database.
- Fixed: a new store's first saves are kept when writing their file fails or is cut off, for example by a full disk. Before,
  such a save could be lost without a message at the next restart, or every later start of the store failed. Where 0.7.1 or
  older wrote two saves on one line of that file, every whole one is read; a cut-off one is named in the log with its memory id
  when it can be read.
- Known limit: `slopymem update` run from 0.7.1 or older still uses that version's own `stop`, which waits for the port only. In
  that one update the new server can start while the old one is finishing a call.
- Going back to 0.7.1 or older: first start each store once on this version and stop it with `slopymem stop`, see SETUP.md.
  Otherwise the older version can read what an interrupted start left behind as its old self would: refuse to start, or
  place memories twice.
- Changed: a store whose files belong to another database than the one it is given is shown as such by `slopymem list` and
  the doctor. If this is found only after the server has started (the database was down at the start), saves are kept on disk and
  searches answer with the reason.
- New: `slopymem doctor` warns of memories that were placed twice.
- Fixed: `slopymem update` goes on with the other stores when one does not restart, and says which.

## 0.7.1

Restart your stores: `slopymem stop <name>` then `slopymem start <name>` (an automatic update does this for you).

- Fixed: a backup made before an update is never replaced by a later one. Before, starting a store again after an update
  that did not come up, or going back a version and forward again, could overwrite it with newer data. The database is
  now backed up before every change of version, back as well as forward, and the 3 newest backups are kept (before: 2).
  Going back a version is therefore refused too when its backup fails (no `pg_dump`, the database down).
  Going back to 0.7.0 or older after a failed update: if `slopymem start <name>` does not report the store up, stop and
  start it again until it does. Otherwise the next update may make no backup.
- Fixed: a store's server that is up but slow to answer is waited for. Before, a second one was started beside it, which
  after an update could leave the old server's later memories without a backup. If it never answers, the error names it.
- Fixed: a save no longer fails on a file system that cannot sync a folder to disk.
- New: `SLOPYMEM_BACKUP_TIMEOUT` (seconds) gives the backup of a very large store longer than 600 s.
- `slopymem doctor` counts the backups as store data, and `remove` and `uninstall` say that the backups stay.

## 0.7.0

Restart your stores: `slopymem stop <name>` then `slopymem start <name>` (an automatic update does this for you).

- New: Windows support for Claude Code (Windows 10/11 x64, PowerShell 5.1 or 7, no admin, no Git). `install.ps1`
  installs it, and an agent can run it to the end (`-Plan -Json`, then `-Yes`). See SETUP.md ("Windows").
- Not yet on Windows: Codex, automatic updates (and `slopymem update`), and a finished uninstall.
- Known gap: a store's local port answers any program on the same machine without a password, on Linux as on Windows;
  a per-install token comes in a later release.
- Linux too: the message for a store server that does not stop in time now says it was "asked to stop".
- Linux too: text files are read and written as UTF-8 whatever the system locale (under a non-UTF-8 locale they are
  now read as UTF-8).
- Linux too: a file with Windows (CRLF) line endings keeps them when slopymemory adds to or rewrites it, so
  `slopymem harness-memory off` then `on` gives such a file back byte for byte.
- On Windows, `slopymem doctor` warns when Claude Code is older than 2.1.139, which the session-start hook needs.
- On Windows, Codex is not registered by the installer (`slopymem doctor` notes it), and `slopymem update` and the
  doctor say that automatic updates come in a later release.
- On Windows, a store is stopped at once; a save in progress is finished on the next start.
- On Windows, the store servers and the embedded Postgres are started by per-user Scheduled Tasks (in the Task
  Scheduler folder `\slopymemory\`; run as you only while you are logged on, no password kept, no admin, no console
  window), so they keep running after the Claude Code session that started them ends. The install plan names them,
  `slopymem doctor` warns when one is missing or broken (`slopymem start <store>` makes it again, without restarting
  a running server), and `slopymem remove <store>` and uninstall remove them. If a task cannot be used, the store's log
  (for Postgres: `pg\log`) says so and the server is started directly.
- On Windows, a server gets the system's variables and the ones it reads, not your whole environment: API keys stay
  out. `SLOPYMEM_SERVER_ENV` (names separated by commas) passes more on.
- Linux too: a few Postgres and doctor messages say more (the reason a started Postgres does not answer; 'exited with
  code N'; the doctor's postgres fix text; a harness command that cannot start is reported instead of crashing).
- Linux too: the install plan looks for the model in the right folder when `HUGGINGFACE_HUB_CACHE`, the older name of
  `HF_HUB_CACHE`, is set.

## 0.6.11

Restart your stores: `slopymem stop <name>` then `slopymem start <name>` (an automatic update does this for you).

- A file anchor's path is checked only for known token shapes (GitHub, OpenAI, AWS and Slack keys, JWTs, private
  keys, URLs with a password), not for random-looking names: a file named by a timestamp and a process id was refused
  as a secret.
- A compact timestamp such as `20000102T030405Z` in a memory's text or a path no longer reads as a secret token.

## 0.6.10

No store restart needed: the command changed.

- `slopymem uninstall` no longer leaves an empty `~/.claude/settings.json` behind
  when the session-start hook was the only thing in it. A settings file that is a link (dotfiles) is kept.

## 0.6.9

No store restart needed: the command and the installer changed.

- The session-start hook no longer fails on input that is not UTF-8, and says nothing about a store when the session's
  folder is not an absolute path of a folder that exists.
- `slopymem link-command` refuses, in one line, to link to a command that does not exist (for example when
  `SLOPYMEM_PYTHON` names an interpreter with no `slopymem` beside it), instead of making a dangling link.
- Asked to replace an older `slopymem` link, the question now says it replaces it and where the old link points.
- `slopymem uninstall` also removes the marks that belong across an update only (the folders already told about a
  missing store, a remembered no to the PATH link, the last automatic update's result), so a reinstall starts clean.
  The stores stay.
- `slopymem doctor` prints the last automatic update only when its outcome and both versions are known.

## 0.6.8

No store restart needed: the launcher, the installer and the command changed.

- slopymemory now updates itself after a session ends, when no other session is open. It takes the newest release only,
  and never a clone with local changes or its own commits. It adds nothing new to another program (no registration,
  hook, offer or PATH link); anything like that waits for your next `slopymem update`. A release whose section starts
  with `Manual update:` is never installed automatically.
- An existing install is asked once, at its next `slopymem update`, whether to turn this on. A new install is asked
  by the installer; `--no-auto-update` answers no. `slopymem update --auto-update on|off` changes it later, and
  `--no-update-check` turns it off too (it needs the daily check).
- Before a store's server first runs newer code, its database is dumped to
  `~/.slopymemory/backups/<store>/<old-version>.dump` (the newest 2 are kept); a failed dump leaves that store
  stopped, with the reason told. Restoring is in SETUP.md.
- The result of an automatic update is told once to you (session start) and once to the agent; `slopymem doctor`,
  `slopymem status --json` (new `update` field) and `~/.slopymemory/logs/update.log` show it. `slopymem update --notes`
  shows what the last update changed.

## 0.6.7

No store restart needed: the installer and the command changed.

- `slopymem` works by name after an install: the installer offers (asks first) to put a link to it in `~/.local/bin`
  (or `$XDG_BIN_HOME`). It never edits your shell's rc files; when that folder is not on your PATH it tells you the
  line to add. A `slopymem` there that is not slopymemory's is left alone. A no is remembered, so `slopymem update`
  does not ask again; `slopymem link-command` asks again when you run it yourself.
  `install.sh --plan` lists it under `command_link`; `slopymem uninstall` removes the link.

## 0.6.6

No store restart needed: the launcher and the command changed. New sessions pick it up; run `slopymem register` once
to get the session-start line in Claude Code.

- After `memory_init` the memory tools now appear in the same Claude Code session. Claude Code uses the newer MCP
  protocol, where the launcher's "the tools changed" notice was silently dropped, so the tools only showed after a
  restart.
- A folder without a memory store can no longer pass for one that has it. The agent's instructions there open with
  "memory is off in this folder — tell the user", and in Claude Code a session started there prints one line to you,
  once per folder (a session-start hook; `slopymem register` asks before adding it to `~/.claude/settings.json`,
  `slopymem uninstall` removes it). `./install.sh --plan` lists it.
- `memory_init` in a folder whose name starts with a digit (such as `3D`) failed on the embedded Postgres; it works.

## 0.6.5

No store restart needed: the command and the installer changed, not the store servers.

- `slopymem status --json [--project <folder>]`: the installed version, the launcher's path, and whether a folder
  has a store, as JSON, without starting anything. For harnesses and plugins that offer memory to their user.
- `./install.sh --plan --json`: everything an install would do — where it writes, which harnesses it changes and
  how, what it downloads, the space it needs, what would stop it — printed before anything happens, changing
  nothing. See SETUP.md#integrating.

## 0.6.4

Restart your stores: `slopymem stop <name>` then `slopymem start <name>`.

- Search works from the first save. A store with fewer than 50 memories used to answer `warming up` with no
  results; now it compares the question directly with each saved memory and returns the closest ones (anchored
  files first, corrected memories marked `superseded_by`). The reply says so in a `message` and in
  `early: {memories, full_search_at}`. From the 50th memory on the full search takes over, as before.
- A save made before the 50th memory says it is kept and already searchable.

## 0.6.3

No store restart needed: only the launcher changed. A harness picks it up when it next starts `slopymem-mcp`.

- `slopymem-mcp --project <folder>` names the project folder the store is for, as an absolute path, apart from the
  folder the harness starts the launcher in — for harnesses that start MCP servers in a sandbox folder of their own.
  Without it nothing changes. A relative, missing or non-folder value is refused by name on every call.

## 0.6.2

Restart your stores: `slopymem stop <name>` then `slopymem start <name>`.

- `memory_save` and `memory_retrieve` no longer take `tenant`. A store is one project's memory, chosen by the folder
  you work in, so the agent says only what to remember, never where. A harness that still sends `tenant` keeps
  working: the argument is ignored.

## 0.6.1

Restart your stores: `slopymem stop <name>` then `slopymem start <name>`.

- A store restarted onto an older version in the middle of a session refuses `files` with the restart command,
  rather than dropping the anchors.
- A save or retrieve that names the same file (and lines) twice with different hashes is refused, rather than one
  silently winning.
- A path with a NUL byte is refused by the store with its reason, rather than failing in the launcher; the message
  for an unreadable file no longer shows the project's full path.
- An anchor is never stored twice, even when a store's warm-up is replayed after a crash; a duplicate an earlier
  0.6.0 store may hold is cleared when the store starts.

## 0.6.0

Restart your stores: `slopymem stop <name>` then `slopymem start <name>`.

- A memory can be anchored to the files it is about: `memory_save` takes `files=[{path, sha256?, line? | lines}]`,
  paths relative to the project root. The launcher fills in each file's sha256 when the harness leaves it out; only
  the hash leaves your project folder, never the file, and the store never reads the disk.
- `memory_retrieve` takes `files=[{path}]`: the memories anchored to those files come first, marked `anchored`, and
  every result shows its anchors. An anchor whose file has changed since the save is marked `stale: true`, one whose
  file is gone `missing: true`; such memories are still shown, to be read as possibly out of date.
- Memories without files are unchanged. A launcher talking to a store server that has not been restarted yet refuses
  `files` with the restart command, rather than letting the anchors be dropped.

## 0.5.1

Restart your stores: `slopymem stop <name>` then `slopymem start <name>`.

- A save or retrieve refused for a bad argument tells the agent why again (a wrong facet key, a malformed concept),
  so it can correct the call. Since 0.5.0 the agent saw only "Error executing tool", read it as the store being
  down, and stopped saving.
- A save whose arguments could never be stored is refused before it is kept: a malformed `save_concepts` list, or a
  NUL byte in any field. Such a save used to be kept, fail when written, and stay counted as failed on every
  retrieve until removed by hand.
- A retrieve with a bad argument is refused as such, before the database is asked: a malformed `query_concepts` list
  (now checked in every dialect), or a `k` below 1, which used to be reported as the database being down.
- A coding store's tools no longer ask for facets, which coding stores do not use.

## 0.5.0

Update with `slopymem update` (the MCP library changes underneath), then restart your stores:
`slopymem stop <name>` then `slopymem start <name>`.

- Built on version 2 of the MCP Python SDK. Harnesses that speak the earlier protocol versions still connect;
  Claude Code was checked end to end.
- A call in flight when its store's server goes away now fails at once, naming the store and its log, and is not
  retried (a save may already have landed); the next call reconnects.
- The store server now answers calls from worker threads; one lock keeps saves, the held-save drain and session
  wiring in order, as before.

## 0.4.1

Restart your stores: `slopymem stop <name>` then `slopymem start <name>`.

- Claude Code's and Codex's configuration is found where they keep it: `CLAUDE_CONFIG_DIR` (and Claude Code's legacy
  `.config.json`) and `CODEX_HOME`; `slopymem doctor` warns when either is not an absolute path.
- A save the database is up for but rejects is told apart from a database that is down; a partial drain is always
  reported; the order of held saves survives a clock stepping back.
- `slopymem doctor --report` names each store's Postgres version; `slopymem update` handles a damaged install record.
- The embedding stack moves to torch 2.14, transformers 5.16 and sentence-transformers 6.1 — proven to give the same
  vectors as before, so stored memories need nothing.

## 0.4.0

Restart your stores: `slopymem stop <name>` then `slopymem start <name>`.

- A save made while the database is down is kept on disk and written in, in order, once it is back; the agent is told
  `held`, with the error. One save is one transaction. `slopymem doctor` shows held saves; `doctor --report` prints a
  block to paste into an issue, without memory text.
- Retrieval finds a memory whose concepts were filed in the other space from the question's, and each result carries up
  to two strongly related memories (same thread, or two shared concepts) under `related`.
- `slopymem update`, and a once-a-day check for a newer version (asked at install; `slopymem update --check off`).
- The usage rules no longer ask agents to label their own choices; memories stay anonymous.

## 0.3

The usage rules the server sends, the reversible harness-memory switch, the registered name `slopymemory`.

## 0.2

Installable by a stranger: one installer, embedded or system Postgres, `slopymem doctor`.

## 0.1

The launcher and one store per project.
