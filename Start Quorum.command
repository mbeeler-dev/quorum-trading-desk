#!/bin/bash
# Double-click to start. Opens one tab per paper account. Close this window or press Ctrl-C to stop.
cd "$(dirname "$0")" || exit 1
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
  echo "Python 3.9 or newer is needed. If macOS offers to install developer tools, accept, then open this file again."
  read -r -p "Press Return to close."; exit 1
fi
(sleep 3; open "http://127.0.0.1:8787/strict"; sleep 1; open "http://127.0.0.1:8787/medium"; sleep 1; open "http://127.0.0.1:8787/dip") &
caffeinate -i python3 quorum.py
read -r -p "Quorum stopped. Press Return to close."
