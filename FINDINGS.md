# FLACCue + Navidrome: Duration = 0 Investigation

## Resolution

**All issues fixed.** After a full Navidrome scan, 453/472 FLACCue tracks have correct durations. The 19 remaining zeros are from an ISO source (CardioWave) which is a different format issue.

**Verified DB result:**
```
Буги-вуги (Музыка и слова М.Науменко) | duration=198.01 | bit_rate=6144 | sample_rate=192000 | channels=2
```

---

## Root Cause

**ffmpeg outputs 16-bit WAV (`pcm_s16le`) regardless of source bit depth.** But `getattr()` used the source FLAC's `bits_per_sample` (e.g., 24) to estimate the WAV file size.

For 24-bit FLAC sources, the estimate was **50% too large** (24/16 = 1.5x). TagLib uses `lseek(SEEK_END)` to get file length, then validates that RIFF chunks fit within it. When the estimate was wrong:

1. `stat()` returned oversized estimate (using 24-bit math)
2. TagLib opened file → FUSE decoded FLAC → actual WAV was smaller (16-bit)
3. TagLib read past actual data → found garbage/zeros → reported `duration=0`

For 16-bit sources (like Тацу at 44.1kHz), the estimate matched and durations were correct. This explained why "not all tracks have zeros" — only 24-bit sources were broken.

### Why the Web UI Showed Correct Durations

The Navidrome web UI uses an HTML5 `<audio>` element that **natively parses WAV headers** for duration, independent of the API. Other clients (Subsonic apps) rely on the API which returns `duration=0` from the DB.

---

## Fixes Applied

### 1. WAV size estimate (critical fix)
Added `WAV_OUTPUT_BYTES_PER_SAMPLE = 2` constant and used it in `getattr()` instead of `f.info.bits_per_sample / 8`:
```python
pcm_size = int(duration * f.info.channels * WAV_OUTPUT_BYTES_PER_SAMPLE * f.info.sample_rate)
pcm_size += WAV_MIN_HEADER_SIZE + 4096  # header + LIST/INFO metadata chunk
```

### 2. WAV padding to match stat size
After decoding in `_decode_track()`, pad with silence bytes so `len(data) == stat size == RIFF header size`. This guarantees TagLib's validation passes.

### 3. Disk-based track cache (`--cache-dir`)
Decoded tracks are written to files on disk instead of held in Python's heap. Reduced memory from **5.3GB to ~200MB** during scans. Cache files are evicted after `--cache-ttl` seconds (default 24 hours).

### 4. Cache persistence across open/close cycles
`release()` no longer deletes cache immediately. A single background cleanup thread evicts stale entries (no open file handles + idle > TTL). Prevents re-decoding the same track when Navidrome opens it multiple times during scanning.

### 5. Minor fixes
- Filter `@eaDir` from directory listings (Synology metadata dirs)
- Add `os.path.isfile()` check in `find_cue_path()` for cue file detection
- Use `fuse.FuseOSError(errno.EROFS)` instead of `ValueError` for write attempts
- Restrict `-f` format to `wav` only (FLAC output has broken size estimation — TODO)
- Remove `numpy` dependency

---

## TagLib Technical Details

**Navidrome's TagLib wrapper** (`adapters/taglib/taglib_wrapper.cpp`):
```cpp
TagLib::FileRef f(filename, true, TagLib::AudioProperties::Fast);
const TagLib::AudioProperties *props(f.audioProperties());
goPutInt(id, "_lengthinmilliseconds", props->lengthInMilliseconds());
goPutInt(id, "_bitrate", props->bitrate());
goPutInt(id, "_channels", props->channels());
goPutInt(id, "_samplerate", props->sampleRate());
```

**TagLib's RIFF parser** iterates chunks with: `while(offset + 8 < File::length())`.
- `File::length()` comes from `lseek(SEEK_END)` = stat size
- If stat size < actual RIFF structure, chunks appear truncated → duration=0
- If stat size > actual RIFF structure, reads beyond data → garbage chunks

**Navidrome v0.58.0**: Only TagLib extractor is supported (ffmpeg extractor removed).

---

## Known Issues

- **FLAC output format broken**: `getattr()` size estimate uses raw PCM formula which doesn't match compressed FLAC size. Only WAV output is supported.
- **CardioWave ISO album**: 19 tracks with duration=0 — source is an ISO image, not standard FLAC+CUE.
- **Library overlap**: `/music/flaccue` is inside `/music`, so "Music Library" also scans FLACCue tracks. Consider restructuring mount paths to avoid duplicates.
- **Synology /tmp is tmpfs**: Use `--cache-dir` pointing to `/volume1/@tmp/flaccue_cache` for real disk caching.

---

## Environment

- **Synology NAS**: SSH alias `synology`, Docker at `/usr/local/bin/docker`
- **FLACCue mount**: `/volume1/Media/data/media/music/flaccue` (source: `/volume1/music`)
- **FLACCue script**: `/var/services/homes/lucidyan/Software/FLACCue/FLACCue`
- **FLACCue venv**: `/var/services/homes/lucidyan/Software/FLACCue/.venv/bin/python`
- **FLACCue log**: `/tmp/flaccue.log`
- **Navidrome container**: `navidrome-navidrome-1`
- **Navidrome DB**: `/data/navidrome.db` inside container
- **Navidrome version**: v0.58.0
- **FLACCue run command**:
  ```bash
  export FUSE_LIBRARY_PATH=/usr/lib/libfuse.so
  nohup ~/Software/FLACCue/.venv/bin/python ~/Software/FLACCue/FLACCue \
    /volume1/music /volume1/Media/data/media/music/flaccue \
    -f wav -v --cache-dir /volume1/@tmp/flaccue_cache \
    > /tmp/flaccue.log 2>&1 & disown
  ```
- **SCP deploy**: `scp -O flaccue.py synology:~/Software/FLACCue/ && ssh synology "cp ~/Software/FLACCue/flaccue.py ~/Software/FLACCue/FLACCue"`
