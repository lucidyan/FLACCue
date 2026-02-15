#!/usr/bin/env bash
# mount_test.sh — Set up and mount FLACCue FUSE filesystem for testing.
#
# Usage:
#   bash tests/mount_test.sh [--keep] [--unmount-only] [--format FMT] [--source DIR] [--mount DIR]
#
# Flags:
#   --keep          Don't clean up on exit (leave mount + temp files)
#   --unmount-only  Just teardown an existing mount, then exit
#   --format FMT    Output format: wav, flac, etc. (default: wav)
#   --source DIR    Source directory (default: data/)
#   --mount DIR     Mount point (default: /tmp/flaccue_test/mount_FMT)
#   --generate      Generate synthetic FLAC instead of using existing data

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# Defaults
SOURCE_DIR="$PROJECT_DIR/data"
FORMAT="wav"
MOUNT_DIR=""
PID_FILE=""
KEEP=false
UNMOUNT_ONLY=false
GENERATE=false

# Parse args
while [[ $# -gt 0 ]]; do
    case "$1" in
        --keep)         KEEP=true; shift ;;
        --unmount-only) UNMOUNT_ONLY=true; shift ;;
        --source)       SOURCE_DIR="$2"; shift 2 ;;
        --mount)        MOUNT_DIR="$2"; shift 2 ;;
        --format|-f)    FORMAT="$2"; shift 2 ;;
        --generate)     GENERATE=true; shift ;;
        *)              echo "Unknown option: $1"; exit 1 ;;
    esac
done

# Set mount dir and PID file based on format (if not overridden)
if [[ -z "$MOUNT_DIR" ]]; then
    MOUNT_DIR="/tmp/flaccue_test/mount_${FORMAT}"
fi
if [[ -z "$PID_FILE" ]]; then
    PID_FILE="$SCRIPT_DIR/.mount_pid_${FORMAT}"
fi

# ── Unmount helper ──────────────────────────────────────────────────
do_unmount() {
    echo "Unmounting..."
    # Kill flaccue process if PID file exists
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid=$(cat "$PID_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            kill "$pid" 2>/dev/null || true
            # Wait up to 5s for process to die
            for i in $(seq 1 50); do
                kill -0 "$pid" 2>/dev/null || break
                sleep 0.1
            done
            # Force kill if still alive
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
        fi
        rm -f "$PID_FILE"
    fi

    # Unmount the FUSE filesystem
    if mount | grep -q "$MOUNT_DIR"; then
        if [[ "$(uname)" == "Darwin" ]]; then
            umount "$MOUNT_DIR" 2>/dev/null || diskutil unmount force "$MOUNT_DIR" 2>/dev/null || true
        else
            fusermount -u "$MOUNT_DIR" 2>/dev/null || umount -l "$MOUNT_DIR" 2>/dev/null || true
        fi
    fi

    if [[ "$KEEP" == false ]]; then
        # Clean up generated data if we made it
        if [[ "$GENERATE" == true ]] && [[ -d "/tmp/flaccue_test/source" ]]; then
            rm -rf "/tmp/flaccue_test/source"
        fi
        # Remove mount point if empty
        rmdir "$MOUNT_DIR" 2>/dev/null || true
        rmdir "$(dirname "$MOUNT_DIR")" 2>/dev/null || true
    fi
    echo "Done."
}

if [[ "$UNMOUNT_ONLY" == true ]]; then
    do_unmount
    exit 0
fi

# ── Cleanup trap (unless --keep) ────────────────────────────────────
if [[ "$KEEP" == false ]]; then
    trap do_unmount EXIT INT TERM
fi

# ── Platform detection ──────────────────────────────────────────────
echo "=== Platform Detection ==="
OS="$(uname)"
echo "OS: $OS"

# Check ffmpeg
if ! command -v ffmpeg &>/dev/null; then
    echo "ERROR: ffmpeg not found. Install it first."
    exit 1
fi
echo "ffmpeg: $(which ffmpeg)"

# Check python3
if ! command -v python3 &>/dev/null; then
    echo "ERROR: python3 not found."
    exit 1
fi
echo "python3: $(which python3)"

# Check FUSE
if [[ "$OS" == "Darwin" ]]; then
    if ! pkgutil --pkg-info io.macfuse.installer.components.core &>/dev/null; then
        echo "ERROR: macFUSE not installed. See https://osxfuse.github.io/"
        exit 1
    fi
    echo "FUSE: macFUSE $(pkgutil --pkg-info io.macfuse.installer.components.core 2>/dev/null | grep version | awk '{print $2}')"
else
    if [[ ! -e /dev/fuse ]]; then
        echo "ERROR: /dev/fuse not found. Install fuse/fuse3."
        exit 1
    fi
    echo "FUSE: /dev/fuse present"
fi

# ── Python venv ─────────────────────────────────────────────────────
echo ""
echo "=== Python Environment ==="
VENV_DIR="$PROJECT_DIR/.venv"
if [[ ! -d "$VENV_DIR" ]]; then
    echo "Creating venv at $VENV_DIR..."
    python3 -m venv "$VENV_DIR"
fi
# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"
echo "venv: $VENV_DIR"

# Install deps
echo "Installing dependencies..."
pip install --quiet ffmpeg-python mutagen numpy
echo "Dependencies installed."

# ── Ensure fuse.py in project root ──────────────────────────────────
if [[ ! -f "$PROJECT_DIR/fuse.py" ]]; then
    echo "Copying fuse.py from synology_package..."
    cp "$PROJECT_DIR/synology_package/FLACCue/fuse.py" "$PROJECT_DIR/fuse.py"
    echo "fuse.py copied to project root."
else
    echo "fuse.py already present in project root."
fi

# ── Generate synthetic FLAC (optional) ──────────────────────────────
if [[ "$GENERATE" == true ]]; then
    echo ""
    echo "=== Generating Synthetic Test Data ==="
    GEN_DIR="/tmp/flaccue_test/source/TestArtist/TestAlbum"
    SOURCE_DIR="/tmp/flaccue_test/source"
    mkdir -p "$GEN_DIR"

    if [[ ! -f "$GEN_DIR/test.flac" ]]; then
        echo "Creating 30s mono 44100Hz 16-bit FLAC (440/880/1320 Hz segments)..."
        ffmpeg -y \
            -f lavfi -i "sine=frequency=440:duration=10:sample_rate=44100" \
            -f lavfi -i "sine=frequency=880:duration=10:sample_rate=44100" \
            -f lavfi -i "sine=frequency=1320:duration=10:sample_rate=44100" \
            -filter_complex "[0][1][2]concat=n=3:v=0:a=1[out]" \
            -map "[out]" \
            -c:a flac -sample_fmt s16 \
            "$GEN_DIR/test.flac" 2>/dev/null
        echo "FLAC created."
    else
        echo "Synthetic FLAC already exists."
    fi

    # Write cue file
    cat > "$GEN_DIR/test.cue" << 'CUEEOF'
REM GENRE Test
REM DATE 2024
PERFORMER "TestArtist"
TITLE "TestAlbum"
FILE "test.flac" WAVE
  TRACK 01 AUDIO
    TITLE "Track One"
    INDEX 01 00:00:00
  TRACK 02 AUDIO
    TITLE "Track Two"
    INDEX 01 00:10:00
  TRACK 03 AUDIO
    TITLE "Track Three"
    INDEX 01 00:20:00
CUEEOF
    echo "Cue file written."

    # Create a dummy cover
    if [[ ! -f "$GEN_DIR/cover.jpg" ]]; then
        # Minimal valid JPEG (smallest possible)
        printf '\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9' > "$GEN_DIR/cover.jpg"
        echo "cover.jpg created."
    fi
fi

# ── Validate source ─────────────────────────────────────────────────
echo ""
echo "=== Source Validation ==="
if [[ ! -d "$SOURCE_DIR" ]]; then
    echo "ERROR: Source directory not found: $SOURCE_DIR"
    echo "Use --generate to create synthetic test data, or --source to specify a path."
    exit 1
fi
echo "Source: $SOURCE_DIR"
echo "Contents:"
find "$SOURCE_DIR" -maxdepth 3 -not -name '.DS_Store' -not -path '*/.DS_Store' | head -30 | sed 's|^|  |'

# Check for at least one .cue file
CUE_COUNT=$(find "$SOURCE_DIR" -name '*.cue' | wc -l | tr -d ' ')
if [[ "$CUE_COUNT" -eq 0 ]]; then
    echo "ERROR: No .cue files found in $SOURCE_DIR"
    exit 1
fi
echo "Found $CUE_COUNT cue file(s)."

# ── Create mount point ──────────────────────────────────────────────
echo ""
echo "=== Mounting FLACCue ==="
mkdir -p "$MOUNT_DIR"
echo "Mount point: $MOUNT_DIR"

# Kill any existing mount first
if mount | grep -q "$MOUNT_DIR"; then
    echo "Existing mount found, unmounting first..."
    do_unmount
    mkdir -p "$MOUNT_DIR"
fi

# ── Launch flaccue.py ───────────────────────────────────────────────
echo "Launching flaccue.py (format: $FORMAT)..."
cd "$PROJECT_DIR"
python3 flaccue.py "$SOURCE_DIR" "$MOUNT_DIR" -f "$FORMAT" -v &
FLACCUE_PID=$!
echo "$FLACCUE_PID" > "$PID_FILE"
echo "PID: $FLACCUE_PID (saved to $PID_FILE)"

# ── Wait for mount ──────────────────────────────────────────────────
echo "Waiting for mount..."
TIMEOUT=15
ELAPSED=0
while [[ $ELAPSED -lt $TIMEOUT ]]; do
    # Check if process died
    if ! kill -0 "$FLACCUE_PID" 2>/dev/null; then
        echo "ERROR: flaccue.py exited prematurely."
        wait "$FLACCUE_PID" 2>/dev/null || true
        rm -f "$PID_FILE"
        exit 1
    fi
    # Check if mount has files
    if ls "$MOUNT_DIR" &>/dev/null && [[ -n "$(ls -A "$MOUNT_DIR" 2>/dev/null)" ]]; then
        echo "Mount ready! (${ELAPSED}s)"
        break
    fi
    sleep 0.5
    ELAPSED=$((ELAPSED + 1))
done

if [[ $ELAPSED -ge $TIMEOUT ]]; then
    echo "ERROR: Mount timed out after ${TIMEOUT}s."
    exit 1
fi

# ── Print status ────────────────────────────────────────────────────
echo ""
echo "=== Mount Status ==="
echo "--- Source (first album dir) ---"
FIRST_CUE=$(find "$SOURCE_DIR" -name '*.cue' -print -quit)
if [[ -n "$FIRST_CUE" ]]; then
    FIRST_ALBUM="$(dirname "$FIRST_CUE")"
    ls -la "$FIRST_ALBUM" 2>/dev/null | head -20
    echo ""
    echo "--- Mounted ---"
    REL_PATH=$(python3 -c "import os.path, sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))" "$FIRST_ALBUM" "$SOURCE_DIR")
    MOUNT_ALBUM="$MOUNT_DIR/$REL_PATH"
    ls -la "$MOUNT_ALBUM" 2>/dev/null | head -30
fi
echo ""
echo "=== Ready for Testing ==="
echo "Run:  python3 tests/validate_mount.py --source '$SOURCE_DIR' --mount '$MOUNT_DIR'"
echo "Cleanup: bash tests/unmount_test.sh"

# If --keep, disable the trap so mount stays up
if [[ "$KEEP" == true ]]; then
    trap - EXIT INT TERM
    echo ""
    echo "Mount is up (--keep). PID: $FLACCUE_PID"
    echo "Run 'bash tests/unmount_test.sh' to clean up."
fi
