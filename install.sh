#!/bin/sh
# agentkit installer for Linux and macOS: uv + task, the kit, any overlays, then `ak install`.
#
#   git clone https://github.com/ai-agentics/agentkit ~/agentkit && ~/agentkit/install.sh [--overlay NAME=URL]
#   sh install.sh [--overlay NAME=URL]... [--dir DIR]      (from anywhere; clones what is missing)
#
# --overlay NAME=URL   clone a private or employer overlay repo to <DIR>-NAME and link it as overlays/NAME (repeatable)
# --dir DIR            where the kit lives (default ~/agentkit, or this clone)
#
# uv and task: if missing, installed with Homebrew when `brew` exists. Otherwise this script downloads and runs
# the official installers (https://astral.sh/uv/install.sh and https://taskfile.dev/install.sh) into ~/.local/bin.
# Those are unpinned network installers: read them first, or install uv and task yourself, or set
# AK_NO_DOWNLOAD=1 to install nothing (it stops, before any package manager or download, if uv or task is missing). AK_KIT_URL overrides the kit clone URL.
#
# Exit codes: 0 installed and healthy; 10 installed, but `ak doctor` reported problems; 5 installed, but some paths were
# skipped (not from agentkit); anything else: not installed (including a uv or Python failure).
# Safe to re-run.
set -eu

BIN="$HOME/.local/bin"
KIT_URL="${AK_KIT_URL:-https://github.com/ai-agentics/agentkit.git}"
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$HERE/Taskfile.yml" ] && [ -f "$HERE/agentkit.json" ]; then KIT="$HERE"; else KIT="$HOME/agentkit"; fi
OVERLAYS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --overlay) [ $# -ge 2 ] || { echo "install.sh: --overlay needs NAME=URL" >&2; exit 2; }; OVERLAYS="$OVERLAYS $2"; shift 2 ;;
    --dir) [ $# -ge 2 ] || { echo "install.sh: --dir needs a path" >&2; exit 2; }; KIT="$2"; shift 2 ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "install.sh: unknown option $1" >&2; exit 2 ;;
  esac
done

say() { printf '==> %s\n' "$*"; }
die() { echo "install.sh: $1" >&2; exit "${2:-1}"; }
ORIG_PATH="$PATH"
export PATH="$BIN:$PATH"
mkdir -p "$BIN"
command -v git >/dev/null || die "git is required" 3

# AK_NO_DOWNLOAD=1 means install nothing: stop before any package manager or download runs.
may_install() {
  [ "${AK_NO_DOWNLOAD:-0}" = 1 ] && die "$1 is missing and AK_NO_DOWNLOAD=1: install $1 yourself, then re-run" 3
  return 0
}
need_curl() { command -v curl >/dev/null || die "curl is required to download $1" 3; }

if ! command -v uv >/dev/null; then
  may_install uv
  if command -v brew >/dev/null; then
    say "installing uv with Homebrew"; brew install uv || die "brew install uv failed" 3
  else
    need_curl uv
    say "downloading the official uv installer from astral.sh"
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="$BIN" INSTALLER_NO_MODIFY_PATH=1 sh || die "uv install failed" 3
  fi
fi
if ! command -v task >/dev/null; then
  may_install task
  if command -v brew >/dev/null; then
    say "installing task with Homebrew"; brew install go-task || die "brew install go-task failed" 3
  else
    need_curl task
    say "downloading the official task installer from taskfile.dev"
    sh -c "$(curl -fsSL https://taskfile.dev/install.sh)" -- -d -b "$BIN" || die "task install failed" 3
  fi
fi

clone() {  # url dir
  if [ -e "$2/.git" ] || { [ "$2" = "$HERE" ] && [ -f "$HERE/agentkit.json" ] && [ -f "$HERE/Taskfile.yml" ]; }; then
    say "have $2"; return 0
  fi
  say "cloning $1 -> $2"
  if command -v gh >/dev/null && gh auth status >/dev/null 2>&1 && case "$1" in https://github.com/*) true;; *) false;; esac; then
    gh repo clone "${1#https://github.com/}" "$2" -- --quiet
  else
    git clone --quiet "$1" "$2"
  fi
}
ak() { uv run --quiet --script "$KIT/tools/ak.py" "$@"; }
# Run ak; 0 and 10 (doctor warnings) are an install, anything else stops this script with ak's code.
must_ak() {
  rc=0; ak "$@" || rc=$?
  case "$rc" in
    0) ;;
    10) WARN=1 ;;
    5) die "ak $1 finished, but some paths were skipped because they exist and are not from agentkit (see 'skip' above). Move them and re-run" 5 ;;
    *) die "ak $1 failed with exit $rc; nothing was reported as installed" "$rc" ;;
  esac
}
WARN=0
mkdir -p "$(dirname "$KIT")"
clone "$KIT_URL" "$KIT" || die "cannot clone $KIT_URL" 6
for o in $OVERLAYS; do
  name="${o%%=*}"; url="${o#*=}"
  [ -n "$name" ] && [ "$name" != "$o" ] && [ -n "$url" ] || die "bad --overlay '$o' (want NAME=URL)" 2
  clone "$url" "$KIT-$name" || die "cannot clone overlay $name from $url" 6
  say "overlay $name"
  must_ak overlay "$name" "$url" --dir "$KIT-$name"
done

say "ak install"
must_ak install

# Put ~/.local/bin on PATH in the startup file the user's shell reads, once, without touching other settings.
# shellcheck disable=SC2016
LINE='export PATH="$HOME/.local/bin:$PATH"'
add_path() {  # file
  [ -f "$1" ] && grep -q 'agentkit: ~/.local/bin' "$1" 2>/dev/null && return 0
  printf '\n# agentkit: ~/.local/bin on PATH\n%s\n' "$LINE" >> "$1"
  say "added ~/.local/bin to PATH in $1"
}
case ":$ORIG_PATH:" in
  *":$BIN:"*) ;;
  *) case "${SHELL:-}" in
       */zsh) add_path "${ZDOTDIR:-$HOME}/.zshrc" ;;
       */bash) add_path "$HOME/.bashrc"
               if [ -f "$HOME/.bash_profile" ] || [ "$(uname)" = Darwin ]; then add_path "$HOME/.bash_profile"; fi ;;
       *) add_path "$HOME/.profile" ;;
     esac
     say "open a new shell, or run this now:  $LINE" ;;
esac
if [ "$WARN" = 1 ]; then
  say "installed, but ak doctor reported problems (see above)"
  exit 10
fi
say "done: try 'ak list SCOPE=p', 'ak doctor', then 'cop-p', 'cc-p' or 'pi-p' to start an agent"
