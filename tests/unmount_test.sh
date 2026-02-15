#!/usr/bin/env bash
# unmount_test.sh — Teardown FLACCue FUSE test mount.
#
# Usage:
#   bash tests/unmount_test.sh [--mount DIR]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$SCRIPT_DIR/.mount_pid"
MOUNT_DIR="/tmp/flaccue_test/mount"

# Parse args
while [[ $# -gt 0 ]]; do
    case "$1" in
        --mount) MOUNT_DIR="$2"; shift 2 ;;
        *)       echo "Unknown option: $1"; exit 1 ;;
    esac
done

echo "=== FLACCue Teardown ==="

# Kill flaccue process
if [[ -f "$PID_FILE" ]]; then
    PID=$(cat "$PID_FILE")
    echo "Killing flaccue PID $PID..."
    if kill -0 "$PID" 2>/dev/null; then
        kill "$PID" 2>/dev/null || true
        # Wait up to 5s
        for i in $(seq 1 50); do
            kill -0 "$PID" 2>/dev/null || break
            sleep 0.1
        done
        # Force kill if still alive
        if kill -0 "$PID" 2>/dev/null; then
            echo "Force killing PID $PID..."
            kill -9 "$PID" 2>/dev/null || true
        fi
    else
        echo "PID $PID already dead."
    fi
    rm -f "$PID_FILE"
else
    echo "No PID file found."
fi

# Unmount
if mount | grep -q "$MOUNT_DIR"; then
    echo "Unmounting $MOUNT_DIR..."
    if [[ "$(uname)" == "Darwin" ]]; then
        umount "$MOUNT_DIR" 2>/dev/null || diskutil unmount force "$MOUNT_DIR" 2>/dev/null || true
    else
        fusermount -u "$MOUNT_DIR" 2>/dev/null || umount -l "$MOUNT_DIR" 2>/dev/null || true
    fi
    echo "Unmounted."
else
    echo "Nothing mounted at $MOUNT_DIR."
fi

# Clean up temp dirs
if [[ -d "/tmp/flaccue_test" ]]; then
    echo "Removing /tmp/flaccue_test/..."
    rm -rf /tmp/flaccue_test
fi

echo "Cleanup complete."
