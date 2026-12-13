#!/bin/sh
# PO-token provider with restart loop; backend still serves if it fails.
( cd /opt/bgutil/server && while true; do node build/main.js; echo "pot provider exited, restarting"; sleep 2; done ) &
exec python3 backend/app.py
