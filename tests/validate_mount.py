#!/usr/bin/env python3
"""validate_mount.py — Validate FLACCue FUSE mount by running 11 tests.

No pip dependencies beyond stdlib. Accepts --source and --mount paths.
Works with any output format (wav, flac, etc.).
Designed to expose known bugs in the local (unpatched) flaccue.py.

Usage:
    python3 tests/validate_mount.py [--source DIR] [--mount DIR]
"""

import argparse
import concurrent.futures
import hashlib
import os
import signal
import struct
import subprocess
import sys
import time
import wave


# ── Timeout helper ──────────────────────────────────────────────────

class TestTimeout(Exception):
    pass


def _alarm_handler(signum, frame):
    raise TestTimeout("Test timed out")


def with_timeout(func, timeout=10):
    """Run func with a timeout. Returns (result, error_str_or_None)."""
    # Use signal.alarm on Unix for main-thread timeouts
    if hasattr(signal, 'SIGALRM'):
        old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
        signal.alarm(timeout)
        try:
            result = func()
            signal.alarm(0)
            return result, None
        except TestTimeout:
            return None, f"Timed out after {timeout}s"
        except Exception as e:
            signal.alarm(0)
            return None, str(e)
        finally:
            signal.signal(signal.SIGALRM, old_handler)
    else:
        # Fallback: thread-based timeout (Windows)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(func)
            try:
                result = future.result(timeout=timeout)
                return result, None
            except concurrent.futures.TimeoutError:
                return None, f"Timed out after {timeout}s"
            except Exception as e:
                return None, str(e)


# ── Discovery ───────────────────────────────────────────────────────

def discover_test_data(source_dir, mount_dir):
    """Walk source and mount to find album dirs with cue-split tracks.

    Returns a list of dicts, each with:
        source_album_dir, mount_album_dir,
        source_files (set), mount_files (set),
        cue_files (list), flac_files (list),
        virtual_tracks (list of wav filenames),
        passthrough_files (list of non-track, non-cue, non-flac files)
    """
    albums = []
    source_dir = os.path.realpath(source_dir)
    mount_dir = os.path.realpath(mount_dir)

    for dirpath, dirnames, filenames in os.walk(source_dir):
        cue_files = [f for f in filenames if f.lower().endswith('.cue')]
        if not cue_files:
            continue
        # Corresponding mount path
        rel = os.path.relpath(dirpath, source_dir)
        mount_album = os.path.join(mount_dir, rel)
        if not os.path.isdir(mount_album):
            continue

        source_files = set(filenames)
        # Use os.listdir but filter out directories
        mount_entries = os.listdir(mount_album)
        mount_files = set(
            f for f in mount_entries
            if not os.path.isdir(os.path.join(mount_album, f))
        )
        mount_dirs = set(
            f for f in mount_entries
            if os.path.isdir(os.path.join(mount_album, f))
        )
        flac_files = [f for f in filenames if f.lower().endswith('.flac')]

        # Virtual tracks = files in mount that aren't in source (only actual files)
        virtual_tracks = sorted([f for f in mount_files if f not in source_files])
        # Passthrough = files in both source and mount (minus cue/flac which should be hidden)
        passthrough = sorted([f for f in mount_files if f in source_files])

        albums.append({
            'source_album_dir': dirpath,
            'mount_album_dir': mount_album,
            'source_files': source_files,
            'mount_files': mount_files,
            'cue_files': cue_files,
            'flac_files': flac_files,
            'virtual_tracks': virtual_tracks,
            'passthrough_files': passthrough,
        })
    return albums


# ── Tests ───────────────────────────────────────────────────────────

def test_directory_listing(albums):
    """Test 1: .cue and .flac hidden; virtual tracks + passthrough visible."""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        # Cue files should NOT appear in mount
        for cue in album['cue_files']:
            if cue in album['mount_files']:
                errors.append(f"[{name}] .cue file '{cue}' still visible in mount")
        # FLAC files referenced by cue should NOT appear
        for flac in album['flac_files']:
            if flac in album['mount_files']:
                errors.append(f"[{name}] .flac file '{flac}' still visible in mount")
        # Virtual tracks should exist
        if not album['virtual_tracks']:
            errors.append(f"[{name}] No virtual tracks found in mount")
    if errors:
        return False, "; ".join(errors[:3])
    total_tracks = sum(len(a['virtual_tracks']) for a in albums)
    return True, f"{total_tracks} virtual tracks across {len(albums)} album(s)"


def test_file_attributes(albums):
    """Test 2: stat() size is a reasonable estimate for WAV data. [BUG#5]"""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        for track in album['virtual_tracks'][:3]:  # Test first 3 tracks
            path = os.path.join(album['mount_album_dir'], track)
            try:
                st = os.stat(path)
                if st.st_size <= 0:
                    errors.append(f"[{name}] '{track}' stat size = {st.st_size}")
                elif st.st_size < 1000:
                    errors.append(f"[{name}] '{track}' stat size suspiciously small: {st.st_size}")
            except OSError as e:
                errors.append(f"[{name}] stat failed for '{track}': {e}")
    if errors:
        return False, "BUG#5: " + "; ".join(errors[:3])
    return True, "stat sizes are positive and reasonable"


def test_audio_headers(albums):
    """Test 3: Virtual tracks have valid headers for their format (WAV or FLAC)."""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        for track in album['virtual_tracks'][:2]:
            path = os.path.join(album['mount_album_dir'], track)
            try:
                with open(path, 'rb') as f:
                    header = f.read(1024)
                if len(header) < 8:
                    errors.append(f"[{name}] '{track}' header too short ({len(header)} bytes)")
                    continue
                if track.lower().endswith('.wav'):
                    # WAV: check RIFF/WAVE/fmt
                    if header[:4] != b'RIFF':
                        errors.append(f"[{name}] '{track}' missing RIFF magic (got {header[:4]!r})")
                        continue
                    if header[8:12] != b'WAVE':
                        errors.append(f"[{name}] '{track}' missing WAVE marker")
                        continue
                    if header[12:16] != b'fmt ':
                        errors.append(f"[{name}] '{track}' missing fmt chunk")
                        continue
                    audio_fmt = struct.unpack_from('<H', header, 20)[0]
                    sample_rate = struct.unpack_from('<I', header, 24)[0]
                    bps = struct.unpack_from('<H', header, 34)[0]
                    if audio_fmt != 1:
                        errors.append(f"[{name}] '{track}' not PCM (format={audio_fmt})")
                    if sample_rate not in (44100, 48000, 96000, 88200):
                        errors.append(f"[{name}] '{track}' unexpected sample_rate={sample_rate}")
                    if bps not in (16, 24, 32):
                        errors.append(f"[{name}] '{track}' unexpected bits_per_sample={bps}")
                elif track.lower().endswith('.flac'):
                    # FLAC: check fLaC magic and STREAMINFO block
                    if header[:4] != b'fLaC':
                        errors.append(f"[{name}] '{track}' missing fLaC magic (got {header[:4]!r})")
                        continue
                    if len(header) < 42:
                        errors.append(f"[{name}] '{track}' FLAC header too short for STREAMINFO")
                        continue
                    # Block type in header[4]: lower 7 bits should be 0 (STREAMINFO)
                    block_type = header[4] & 0x7F
                    if block_type != 0:
                        errors.append(f"[{name}] '{track}' first block not STREAMINFO (type={block_type})")
                        continue
                    block_len = header[5] << 16 | header[6] << 8 | header[7]
                    if block_len != 34:
                        errors.append(f"[{name}] '{track}' STREAMINFO block_len={block_len}, expected 34")
                    # Parse sample rate (20 bits starting at byte 18)
                    sr = header[18] << 12 | header[19] << 4 | (header[20] >> 4)
                    channels = ((header[20] >> 1) & 0x07) + 1
                    bps = ((header[20] & 0x01) << 4 | (header[21] >> 4)) + 1
                    if sr not in (44100, 48000, 96000, 88200):
                        errors.append(f"[{name}] '{track}' unexpected sample_rate={sr}")
                    if bps not in (16, 24, 32):
                        errors.append(f"[{name}] '{track}' unexpected bits_per_sample={bps}")
                else:
                    # Unknown format — just check it's not empty
                    if len(header) < 8:
                        errors.append(f"[{name}] '{track}' file too small")
            except Exception as e:
                errors.append(f"[{name}] '{track}' read error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    fmt = "WAV" if any(t.endswith('.wav') for a in albums for t in a['virtual_tracks']) else "FLAC"
    return True, f"{fmt} audio headers valid"


def _get_duration_ffprobe(path):
    """Get duration in seconds via ffprobe. Returns float or None."""
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'csv=p=0', path],
            capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and result.stdout.strip():
            return float(result.stdout.strip())
    except (subprocess.TimeoutExpired, ValueError):
        pass
    return None


def _get_duration_header(path):
    """Get duration from file header only (no full decode). For WAV uses
    wave module, for FLAC reads STREAMINFO total_samples."""
    ext = os.path.splitext(path)[1].lower()
    if ext == '.wav':
        try:
            wf = wave.open(path, 'rb')
            nframes = wf.getnframes()
            framerate = wf.getframerate()
            wf.close()
            if framerate > 0:
                return nframes / framerate
        except Exception:
            pass
    elif ext == '.flac':
        try:
            with open(path, 'rb') as f:
                header = f.read(42)
            if header[:4] == b'fLaC' and len(header) >= 26:
                sr = header[18] << 12 | header[19] << 4 | (header[20] >> 4)
                # total_samples: 36-bit field
                total_samples = ((header[21] & 0x0F) << 32 |
                                 header[22] << 24 | header[23] << 16 |
                                 header[24] << 8 | header[25])
                if sr > 0 and total_samples > 0:
                    return total_samples / sr
        except Exception:
            pass
    return None


def test_track_durations(albums):
    """Test 4: Track durations are sane (not 10 hours). [BUG#7]"""
    errors = []
    MAX_REASONABLE_DURATION = 3600  # 1 hour should be way more than enough
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        # Test the last track especially (that's where bug #7 manifests)
        tracks_to_test = album['virtual_tracks'][-2:] if len(album['virtual_tracks']) >= 2 else album['virtual_tracks']
        for track in tracks_to_test:
            path = os.path.join(album['mount_album_dir'], track)
            try:
                duration = _get_duration_ffprobe(path)
                if duration is None:
                    errors.append(f"[{name}] '{track}' ffprobe could not get duration")
                    continue
                if duration > MAX_REASONABLE_DURATION:
                    errors.append(f"BUG#7: [{name}] '{track}' duration={duration:.1f}s (>{MAX_REASONABLE_DURATION}s)")
                elif duration <= 0:
                    errors.append(f"[{name}] '{track}' duration={duration:.1f}s (non-positive)")
            except Exception as e:
                errors.append(f"[{name}] '{track}' duration check error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    return True, "All track durations are sane"


def test_header_duration(albums):
    """Test 5: Header-reported duration matches actual audio data.

    Media servers (Navidrome, Plex) read duration from the file header
    without fully decoding. WAV: data chunk size. FLAC: STREAMINFO
    total_samples. If the header is wrong, the server shows incorrect
    duration and seeking breaks.
    """
    errors = []
    warnings = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        for track in album['virtual_tracks']:
            path = os.path.join(album['mount_album_dir'], track)
            ext = os.path.splitext(track)[1].lower()
            try:
                def _check(p=path, e=ext):
                    header_dur = _get_duration_header(p)
                    if header_dur is None:
                        return None, f"Could not parse {e} header duration"
                    actual_dur = _get_duration_ffprobe(p)
                    if actual_dur is None:
                        return None, "ffprobe could not get duration"
                    # Also check stat size vs actual read
                    stat_size = os.stat(p).st_size
                    with open(p, 'rb') as f:
                        actual_size = len(f.read())
                    return (header_dur, actual_dur, stat_size, actual_size), None

                result, err = with_timeout(_check, timeout=60)
                if err:
                    errors.append(f"[{name}] '{track}': {err}")
                    continue
                if result is None:
                    continue
                vals, inner_err = result
                if inner_err:
                    errors.append(f"[{name}] '{track}': {inner_err}")
                    continue
                header_dur, actual_dur, stat_size, actual_size = vals
                # Critical: header duration must match ffprobe within 0.5s.
                if abs(header_dur - actual_dur) > 0.5:
                    errors.append(
                        f"[{name}] '{track}' header says {header_dur:.1f}s "
                        f"but ffprobe says {actual_dur:.1f}s"
                    )
                # Warn if stat size doesn't match actual read size
                if stat_size != actual_size:
                    warnings.append(
                        f"[{name}] '{track}' stat={stat_size}B actual={actual_size}B "
                        f"(diff={stat_size - actual_size}B)"
                    )
            except Exception as e:
                errors.append(f"[{name}] '{track}' error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    fmt = os.path.splitext(albums[0]['virtual_tracks'][0])[1].upper().lstrip('.') if albums and albums[0]['virtual_tracks'] else "?"
    detail = f"{fmt} header durations match actual audio for all tracks"
    if warnings:
        detail += f" ({len(warnings)} size warnings)"
    return True, detail


def test_size_vs_actual(albums):
    """Test 6: stat size vs actual read size match. [BUG#5]"""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        for track in album['virtual_tracks'][:3]:
            path = os.path.join(album['mount_album_dir'], track)
            try:
                stat_size = os.stat(path).st_size
                def _read_all(p=path):
                    with open(p, 'rb') as f:
                        return len(f.read())
                actual_size, err = with_timeout(_read_all, timeout=30)
                if err:
                    errors.append(f"[{name}] '{track}' read error: {err}")
                    continue
                if stat_size != actual_size:
                    errors.append(
                        f"BUG#5: [{name}] '{track}' stat={stat_size} != actual={actual_size} "
                        f"(diff={stat_size - actual_size})"
                    )
            except Exception as e:
                errors.append(f"[{name}] '{track}' error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    return True, "stat sizes match actual read sizes"


def test_read_offsets(albums):
    """Test 6: Read at different offsets returns non-empty, distinct data."""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        if not album['virtual_tracks']:
            continue
        track = album['virtual_tracks'][0]
        path = os.path.join(album['mount_album_dir'], track)
        try:
            stat_size = os.stat(path).st_size
            with open(path, 'rb') as f:
                # Read at offset 0
                f.seek(0)
                chunk0 = f.read(4096)
                # Read at middle
                mid = max(0, stat_size // 2)
                f.seek(mid)
                chunk_mid = f.read(4096)
                # Read near end
                near_end = max(0, stat_size - 4096)
                f.seek(near_end)
                chunk_end = f.read(4096)

            if not chunk0:
                errors.append(f"[{name}] '{track}' offset 0 returned empty")
            if not chunk_mid:
                errors.append(f"[{name}] '{track}' mid offset returned empty")
            if not chunk_end:
                errors.append(f"[{name}] '{track}' near-end offset returned empty")
            # At least start and mid should differ (unless file is tiny)
            if stat_size > 8192 and chunk0 == chunk_mid:
                errors.append(f"[{name}] '{track}' offset 0 and mid returned identical data")
        except Exception as e:
            errors.append(f"[{name}] '{track}' offset read error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    return True, "Reads at different offsets return distinct data"


def test_eof_handling(albums):
    """Test 7: Reading past EOF returns empty, doesn't crash/hang. [BUG#4]"""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        if not album['virtual_tracks']:
            continue
        track = album['virtual_tracks'][0]
        path = os.path.join(album['mount_album_dir'], track)

        def _eof_test(p=path):
            with open(p, 'rb') as f:
                # Read entire file
                data = f.read()
                # Now try to read 1 more byte — should return b""
                extra = f.read(1)
                return data, extra

        result, err = with_timeout(_eof_test, timeout=15)
        if err:
            errors.append(f"BUG#4: [{name}] '{track}' EOF test: {err}")
        elif result is not None:
            data, extra = result
            if extra != b"":
                errors.append(
                    f"BUG#4: [{name}] '{track}' read past EOF returned {len(extra)} bytes "
                    f"instead of empty"
                )
            if not data:
                errors.append(f"[{name}] '{track}' file read returned empty")
    if errors:
        return False, "; ".join(errors[:3])
    return True, "EOF handling correct (no hang, returns empty)"


def test_concurrent_reads(albums):
    """Test 8: Multiple threads reading different tracks simultaneously."""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        tracks = album['virtual_tracks'][:3]
        if len(tracks) < 2:
            continue

        def _read_and_hash(track_name, album_dir=album['mount_album_dir']):
            path = os.path.join(album_dir, track_name)
            with open(path, 'rb') as f:
                data = f.read()
            return hashlib.md5(data).hexdigest()

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                futures = {pool.submit(_read_and_hash, t): t for t in tracks}
                results = {}
                for future in concurrent.futures.as_completed(futures, timeout=60):
                    track_name = futures[future]
                    try:
                        md5 = future.result()
                        results[track_name] = md5
                    except Exception as e:
                        errors.append(f"[{name}] '{track_name}' concurrent read failed: {e}")

            # All hashes should be different (different tracks)
            hashes = list(results.values())
            if len(hashes) != len(set(hashes)):
                errors.append(f"[{name}] Some tracks have identical md5 — possible cross-read bug")
        except concurrent.futures.TimeoutError:
            errors.append(f"[{name}] Concurrent reads timed out")
        except Exception as e:
            errors.append(f"[{name}] Concurrent test error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    return True, "Concurrent reads succeeded with distinct hashes"


def test_passthrough(albums):
    """Test 9: Non-cue files (cover.jpg, etc.) pass through unchanged."""
    errors = []
    tested = 0
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        for fname in album['passthrough_files']:
            # Skip directories, hidden files
            src_path = os.path.join(album['source_album_dir'], fname)
            mnt_path = os.path.join(album['mount_album_dir'], fname)
            if not os.path.isfile(src_path) or fname.startswith('.'):
                continue
            # Skip flac files (they may or may not be hidden depending on cue)
            if fname.lower().endswith(('.flac', '.cue')):
                continue
            try:
                with open(src_path, 'rb') as f:
                    src_data = f.read()
                with open(mnt_path, 'rb') as f:
                    mnt_data = f.read()
                if src_data != mnt_data:
                    errors.append(
                        f"[{name}] '{fname}' differs: src={len(src_data)} mount={len(mnt_data)}"
                    )
                tested += 1
            except Exception as e:
                errors.append(f"[{name}] '{fname}' passthrough error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    if tested == 0:
        return True, "No passthrough files found to test (skipped)"
    return True, f"{tested} passthrough file(s) match source"


def test_data_integrity(albums):
    """Test 10: Reading same track twice yields identical data."""
    errors = []
    for album in albums:
        name = os.path.basename(album['source_album_dir'])
        if not album['virtual_tracks']:
            continue
        track = album['virtual_tracks'][0]
        path = os.path.join(album['mount_album_dir'], track)
        try:
            def _read_all(p=path):
                with open(p, 'rb') as f:
                    return f.read()

            data1, err1 = with_timeout(_read_all, timeout=30)
            if err1:
                errors.append(f"[{name}] '{track}' first read: {err1}")
                continue
            # Brief pause
            time.sleep(2)
            data2, err2 = with_timeout(_read_all, timeout=30)
            if err2:
                errors.append(f"[{name}] '{track}' second read: {err2}")
                continue
            md5_1 = hashlib.md5(data1).hexdigest()
            md5_2 = hashlib.md5(data2).hexdigest()
            if md5_1 != md5_2:
                errors.append(
                    f"[{name}] '{track}' inconsistent: "
                    f"read1={md5_1} read2={md5_2} "
                    f"(len1={len(data1)} len2={len(data2)})"
                )
        except Exception as e:
            errors.append(f"[{name}] '{track}' integrity error: {e}")
    if errors:
        return False, "; ".join(errors[:3])
    return True, "Repeated reads return identical data"


# ── Runner ──────────────────────────────────────────────────────────

TESTS = [
    ("Directory Listing",     None,    test_directory_listing),
    ("File Attributes",       "BUG#5", test_file_attributes),
    ("Audio Headers",         None,    test_audio_headers),
    ("Track Durations",       "BUG#7", test_track_durations),
    ("Header Duration",       "BUG#7", test_header_duration),
    ("Size vs Actual",        "BUG#5", test_size_vs_actual),
    ("Read Offsets",          None,    test_read_offsets),
    ("EOF Handling",          "BUG#4", test_eof_handling),
    ("Concurrent Reads",      None,    test_concurrent_reads),
    ("Passthrough",           None,    test_passthrough),
    ("Data Integrity",        None,    test_data_integrity),
]


def main():
    parser = argparse.ArgumentParser(description="Validate FLACCue FUSE mount")
    parser.add_argument('--source', default='/tmp/flaccue_test/source',
                        help='Source directory (default: /tmp/flaccue_test/source)')
    parser.add_argument('--mount', default='/tmp/flaccue_test/mount',
                        help='Mount directory (default: /tmp/flaccue_test/mount)')
    args = parser.parse_args()

    source = os.path.realpath(args.source)
    mount = os.path.realpath(args.mount)

    print(f"Source: {source}")
    print(f"Mount:  {mount}")
    print()

    # Verify mount is accessible
    if not os.path.isdir(mount):
        print(f"ERROR: Mount directory does not exist: {mount}")
        sys.exit(1)
    if not os.listdir(mount):
        print(f"ERROR: Mount directory is empty: {mount}")
        sys.exit(1)

    # Discover test data
    albums = discover_test_data(source, mount)
    if not albums:
        print("ERROR: No albums with .cue files found in source/mount.")
        sys.exit(1)

    total_tracks = sum(len(a['virtual_tracks']) for a in albums)
    print(f"Discovered {len(albums)} album(s) with {total_tracks} virtual track(s)")
    print()

    # Run tests
    total = len(TESTS)
    passed = 0
    failed = 0
    known_bugs = 0

    for i, (name, bug_tag, test_func) in enumerate(TESTS, 1):
        label = f"[{i:2d}/{total}] {name}"
        dots = "." * (50 - len(label))

        # Run the test with a timeout wrapper
        def _run(fn=test_func, a=albums):
            return fn(a)

        result, err = with_timeout(_run, timeout=120)

        if err:
            # Timeout or exception running the test itself
            tag = f" [{bug_tag}]" if bug_tag else ""
            print(f"{label} {dots} FAIL{tag}: {err}")
            failed += 1
            if bug_tag:
                known_bugs += 1
        elif result is not None:
            ok, detail = result
            if ok:
                print(f"{label} {dots} PASS  ({detail})")
                passed += 1
            else:
                tag = f" [{bug_tag}]" if bug_tag else ""
                print(f"{label} {dots} FAIL{tag}: {detail}")
                failed += 1
                if bug_tag:
                    known_bugs += 1
        else:
            print(f"{label} {dots} ERROR (no result)")
            failed += 1

    # Summary
    print()
    bug_note = f" ({known_bugs} known bug(s) detected)" if known_bugs else ""
    print(f"Summary: {passed} PASS, {failed} FAIL{bug_note}")
    sys.exit(0 if failed == 0 else 1)


if __name__ == '__main__':
    main()
