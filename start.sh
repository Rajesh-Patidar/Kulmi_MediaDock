#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "Create the .venv and install requirements as described in README.md."
  exit 1
fi
exec .venv/bin/python main.py
