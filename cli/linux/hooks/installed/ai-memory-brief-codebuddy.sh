#!/usr/bin/env sh
# ai-memory hook wrapper (Linux / Git Bash). Reads the payload on stdin and dispatches by hook_event_name.
# Register it for SessionStart and Stop in the client hooks config.
exec ai-memory hook codebuddy
