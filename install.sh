#!/usr/bin/env bash
# Install your agent, or update the one you have. The same command does both:
#
#   curl -fsSL https://raw.githubusercontent.com/theneelbuilds/always-on-agent/main/install.sh | bash
#
# First time: downloads it to ~/always-on-agent and runs ./setup.
# After that: gets the latest code and restarts it. Your settings (.env), the
# agent's workspace (agent/) and its memory are never touched.
#
# Somewhere else:  ... | ALWAYS_ON_AGENT_DIR=~/my-agent bash
set -euo pipefail
REPO=https://github.com/theneelbuilds/always-on-agent.git
DIR=${ALWAYS_ON_AGENT_DIR:-$HOME/always-on-agent}

command -v git >/dev/null || { echo "Install git first (macOS: xcode-select --install; Linux: sudo apt install -y git)."; exit 1; }
command -v docker >/dev/null || { echo "Install Docker first: https://www.docker.com/products/docker-desktop/ (Linux server: curl -fsSL https://get.docker.com | sh)"; exit 1; }

if [ ! -d "$DIR/.git" ]; then
  [ -e "$DIR" ] && { echo "$DIR exists but isn't the agent. Move it, or pick another folder with ALWAYS_ON_AGENT_DIR=..."; exit 1; }
  echo "Downloading your agent to $DIR..."
  git clone -q "$REPO" "$DIR"
  cd "$DIR"
  exec ./setup "$@" </dev/tty   # setup asks questions: read them from the keyboard, not from curl
fi

cd "$DIR"
if [ ! -f .env ]; then
  git pull -q --ff-only origin main || true
  echo "Not set up yet: running setup."
  exec ./setup "$@" </dev/tty
fi
if [ -x bin/update ]; then
  bin/update
else  # an install from before bin/update: get it, and restart onto the new code
  git checkout -q main && git pull -q --ff-only origin main && bin/restart
fi
[ -f updates/.installed ] || bin/install-updater          # so the agent can update itself too
