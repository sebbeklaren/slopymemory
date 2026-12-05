#!/usr/bin/env bash
# slopymemory installer — Linux, no root. Six announced, idempotent steps; a second run repairs whatever is
# missing and changes nothing that is already right. Nothing here edits your shell's rc files; the one PATH
# change it offers is a link to slopymem in ~/.local/bin ($XDG_BIN_HOME), asked first.
#
#   ./install.sh [--yes] [--postgres system|embedded] [--no-harness] [--no-update-check] [--no-auto-update]
#
#   --yes         answer every question with yes (the download size is still printed first)
#   --postgres    which Postgres new stores go on; default: the system one when it can provision, else embedded
#   --no-harness  do not register the launcher in any coding harness (later: slopymem register <harness>)
#   --no-update-check  do not check once a day whether a newer slopymemory is out (later: slopymem update --check on)
#   --no-auto-update   do not update by itself after a session ends (later: slopymem update --auto-update on)
#   --plan --json      change nothing: print, as one JSON object, every place the install would write, every harness
#                      it would change, what it would download, and the free space it needs (for a consent screen)
#
# Everything lands under $SLOPYMEM_HOME (default ~/.slopymemory): the venv, the stores, the embedded Postgres.
set -euo pipefail
cd "$(dirname "$0")"
HOME_DIR="${SLOPYMEM_HOME:-$HOME/.slopymemory}"
VENV="$HOME_DIR/venv"
YES=0; PG=""; HARNESS=1; CHECK=""; AUTO=""; AUTORUN=0; PLAN=0; JSON=0
while [ $# -gt 0 ]; do
  case "$1" in
    --yes) YES=1;;
    --postgres=*) PG="${1#*=}";;
    --postgres) [ $# -ge 2 ] || { echo "--postgres needs a value: system or embedded"; exit 2; }; shift; PG="$1";;
    --no-harness) HARNESS=0;;
    --no-update-check) CHECK=no;;
    --no-auto-update) AUTO=no;;
    # slopymem update --auto-run's own re-run (not a user flag, never recorded): asks nothing, adds nothing new to
    # another program (step 5 only brings what is there up to date), no summary, no closing lines
    --auto-run) AUTORUN=1; YES=1;;
    --plan) PLAN=1;;
    --json) JSON=1;;
    -h|--help) sed -n '2,16p' "$0"; exit 0;;
    *) echo "unknown flag $1 (try --help)"; exit 2;;
  esac
  shift
done
case "$PG" in system|embedded) ;; "") ;; *) echo "--postgres takes system or embedded, not '$PG'"; exit 2;; esac
# an automatic update needs the daily check to know a newer release is out: no check, no automatic update
[ "$CHECK" = no ] && AUTO=no
YESFLAG=""; [ "$YES" = 1 ] && YESFLAG="--yes"
if [ "$PLAN" = 1 ]; then
  # Nothing below this block runs: the plan is computed by the same code the install uses, on whatever interpreter is
  # here (standard library only), and nothing is fetched, written or asked.
  [ "$JSON" = 1 ] || { echo "--plan prints JSON only: use --plan --json"; exit 2; }
  PY=""
  for c in python3.13 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      PY="$(command -v "$c")"; break
    fi
  done
  [ -n "$PY" ] || { printf '{"schema": 1, "blockers": ["no Python 3.11 or newer here to compute the plan with; the install itself would fetch Python 3.13 through uv"]}\n'; exit 1; }
  exec "$PY" -B -c "import sys; sys.path.insert(0, 'src'); from slopymemory.install_plan import main; sys.exit(main(sys.argv[1:]))" "$VENV" "$HOME_DIR" "$HARNESS" "$PG" "$CHECK" "$AUTO"
fi
[ "$JSON" = 0 ] || { echo "--json goes with --plan"; exit 2; }
say() { printf '\n== %s\n' "$*"; }
[ "$(uname -s)" = Linux ] || { echo "Linux only for now — see SETUP.md#python"; exit 1; }
# The one system tool the package shells out to (slopymem stop, remove, the doctor's servers check) — checked here,
# before step 1 fetches anything, so "the installer stops before downloading anything when ss is missing" is true.
# check_tools() in install_steps.py repeats this during the preflight (step 2): a second line of defence, not the
# first — by then uv and Python 3.13 may already have been downloaded.
command -v ss >/dev/null 2>&1 || { echo "ss not found — slopymem uses it (from iproute2) to find the process on a store's port: slopymem stop, remove and the doctor's servers check. Install iproute2 (e.g. apt install iproute2) and re-run — see SETUP.md#servers"; exit 1; }

say "1/6 uv + Python 3.13"
if command -v uv >/dev/null 2>&1; then
  echo "uv $(uv --version | awk '{print $2}') found: $(command -v uv)"
else
  echo "uv not found; installing it into ~/.local/bin (the official installer, no root, your shell rc files untouched)"
  command -v curl >/dev/null 2>&1 || { echo "curl is needed to fetch the uv installer (or install uv yourself: https://docs.astral.sh/uv/) — see SETUP.md#python"; exit 1; }
  curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh || { echo "the uv installer failed (its message is above) — see SETUP.md#python"; exit 1; }
  export PATH="$HOME/.local/bin:$PATH"
  command -v uv >/dev/null 2>&1 || { echo "uv did not land on PATH; add ~/.local/bin to PATH and re-run — see SETUP.md#python"; exit 1; }
fi
# --system: a system or uv-managed interpreter, never one from a venv that happens to be active or lie in this checkout
if PY="$(uv python find --system 3.13 2>/dev/null)"; then
  echo "Python 3.13: $PY"
else
  echo "Python 3.13 not found; uv will download one (about 30 MB, no root): uv python install 3.13"
  uv python install 3.13 || { echo "uv could not install Python 3.13 (its message is above) — see SETUP.md#python"; exit 1; }
  PY="$(uv python find --system 3.13)" || { echo "Python 3.13 was installed but uv does not find it — see SETUP.md#python"; exit 1; }
fi

say "2/6 the package (venv at $VENV)"
mkdir -p "$HOME_DIR"
# The preflight runs on the bare interpreter (standard library only): the real download size read from uv.lock
# minus what uv's cache already holds, the 4 GB free-space gate, and the question — before anything is fetched.
"$PY" -B -c "import sys; sys.path.insert(0, 'src'); from slopymemory.install_steps import preflight; sys.exit(preflight(sys.argv[1], yes=sys.argv[2] == '1'))" "$VENV" "$YES"
# The lock, exactly (--frozen); the CPU torch index is in pyproject.toml; no dev tools; the package copied into the
# venv (--no-editable), so this checkout can be deleted afterwards. Our own package is always rebuilt from THIS checkout
# (--reinstall-package: uv would otherwise reuse a wheel it built from an older checkout); everything else that is
# already right is left alone.
UV_PROJECT_ENVIRONMENT="$VENV" uv sync --frozen --no-dev --no-editable --reinstall-package slopymemory --python "$PY" \
  || { echo "uv sync failed (its message is above); re-run to resume — see SETUP.md#package"; exit 1; }
"$VENV/bin/python" -c "import slopymemory, agent_memory; print('package ok')" \
  || { echo "the package does not import from $VENV — see SETUP.md#package"; exit 1; }
# The daily update check: asked once, the answer kept across re-runs (slopymem update --check on|off changes it). The
# only thing it ever sends is `git ls-remote` to this clone's own remote.
if [ -z "$CHECK" ]; then
  CHECK="$("$VENV/bin/python" -c "from slopymemory import updates; i = updates.read_install(); print('' if i is None or 'update_check' not in i else ('yes' if i['update_check'] else 'no'))" 2>/dev/null || true)"
fi
if [ -z "$CHECK" ]; then
  if [ "$YES" = 1 ]; then CHECK=yes; else
    printf "Check once a day whether a newer slopymemory is out? It runs git ls-remote against this clone's remote; nothing about you is sent. [Y/n] "
    ans=""; read -r ans || true
    case "$ans" in [nN]*) CHECK=no;; *) CHECK=yes;; esac
    echo
  fi
fi
# Automatic updates: asked once like the check (an install recorded before the question existed is asked at its next
# update), the answer kept across re-runs. An automatic run never asks: the record's answer stands.
if [ -z "$AUTO" ]; then
  AUTO="$("$VENV/bin/python" -c "from slopymemory import updates; i = updates.read_install(); print('' if i is None or 'auto_update' not in i else ('yes' if i['auto_update'] else 'no'))" 2>/dev/null || true)"
fi
if [ -z "$AUTO" ]; then
  if [ "$AUTORUN" = 1 ]; then AUTO=no; elif [ "$YES" = 1 ]; then AUTO=yes; else
    printf "Keep slopymemory up to date by itself? It updates after a session ends, backs your stores up first, and tells you what changed. [Y/n] "
    ans=""; read -r ans || true
    case "$ans" in [nN]*) AUTO=no;; *) AUTO=yes;; esac
    echo
  fi
fi
[ "$AUTO" = yes ] && CHECK=yes
FLAGS=""; [ "$HARNESS" = 0 ] && FLAGS="--no-harness"; [ -n "$PG" ] && FLAGS="${FLAGS:+$FLAGS }--postgres=$PG"
"$VENV/bin/slopymem" record-install --source "$PWD" --flags="$FLAGS" --update-check "$CHECK" --auto-update "$AUTO" \
  || { echo "could not write the install record — see SETUP.md#update"; exit 1; }

say "3/6 Postgres"
# probes the system Postgres and offers it; else the embedded one; verifies either with a scratch database
"$VENV/bin/slopymem" install-postgres ${PG:+--postgres "$PG"} $YESFLAG

say "4/6 the embedder model (once, about 0.5 GB, into the shared Hugging Face cache)"
"$VENV/bin/slopymem" install-model $YESFLAG

say "5/6 harnesses and the command"
EXISTING=""; [ "$AUTORUN" = 1 ] && EXISTING="--existing-only"     # an automatic run adds nothing new to another program
if [ "$HARNESS" = 1 ]; then
  # --no-summary: step 6 prints the one first-run summary this run gets, after the doctor.
  "$VENV/bin/slopymem" register --detected --no-summary $YESFLAG $EXISTING
else
  echo "skipped (--no-harness); register later: slopymem register <harness>"
fi
# slopymem on PATH: a link in ~/.local/bin ($XDG_BIN_HOME), asked first; never a shell rc edit, never a failure
"$VENV/bin/slopymem" link-command --installer $YESFLAG $EXISTING || echo "slopymem was not linked (see above); the command is $VENV/bin/slopymem"

say "6/6 doctor"
# The doctor is the report, not a gate: it runs to the end and every FAIL line names its section in SETUP.md. Its
# verdict decides the closing line and the exit status — success only when nothing failed, or when the one FAIL is the
# harnesses check on a run that skipped harnesses on purpose.
REPORT="$(mktemp)"; trap 'rm -f "$REPORT"' EXIT
"$VENV/bin/slopymem" doctor | tee "$REPORT" || true
grep -q '^doctor:' "$REPORT" || { echo "the doctor did not run to its verdict line — see SETUP.md#package"; exit 1; }
[ "$AUTORUN" = 1 ] || "$VENV/bin/slopymem" summary || true
FAILS="$(awk '$1 == "FAIL" {print $2}' "$REPORT")"
N="$(printf '%s\n' "$FAILS" | grep -c . || true)"
if [ "$AUTORUN" = 1 ]; then                       # the run's log has the doctor; its verdict is the exit status
  { [ "$N" = 0 ] || { [ "$HARNESS" = 0 ] && [ "$FAILS" = harnesses ]; }; } && exit 0 || exit 1
fi
# by what it runs, not by where it is: a `slopymem` on PATH that is someone else's is never called ours
ON_PATH="$(command -v slopymem 2>/dev/null || true)"
if [ -n "$ON_PATH" ] && [ "$(readlink -f "$ON_PATH" 2>/dev/null || true)" = "$(readlink -f "$VENV/bin/slopymem" 2>/dev/null || true)" ]; then
  printf 'The command is slopymem.\n'
else
  printf 'The command is %s/bin/slopymem (slopymem link-command puts it on your PATH).\n' "$VENV"
fi
if [ "$N" = 0 ]; then
  printf '\nDone. Open any project and ask your agent to set up memory.\n'
elif [ "$HARNESS" = 0 ] && [ "$FAILS" = harnesses ]; then
  printf '\nInstalled. The one FAIL above is expected with --no-harness (the launcher is registered nowhere yet):\n'
  printf 'slopymem register <harness> when you want it, then open any project and ask your agent to set up memory.\n'
else
  printf '\nInstalled, but the doctor found %s problem(s) above — fix them, then: open any project and ask your agent to set up memory.\n' "$N"
  exit 1
fi
