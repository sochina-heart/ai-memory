#!/usr/bin/env sh
# ai-memory hook wrapper (Linux / Git Bash). Reads the payload on stdin and dispatches by hook_event_name.
# Register it for sessionStart, stop and preCompact in ~/.cursor/hooks.json.
exec ai-memory hook cursor
