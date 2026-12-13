#!/bin/sh
# Start the PO-token provider (YouTube bot-check fix) in the background,
# then run the backend. If the provider fails, the backend still serves
# every other platform.
node /opt/bgutil/server/build/main.js &
exec python3 backend/app.py
