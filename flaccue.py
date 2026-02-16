#!/usr/bin/env python3

"""FUSE filesystem to parse .cue files into separate tracks.

Note that you do not want to run this as root as this will
give anyone read access to any file by just prepending /flaccue/.
"""


import errno
import hashlib
import os
import struct
import tempfile

import ffmpeg
import mutagen
import time
import threading

import sys
sys.path.insert(0, '.')


import fuse


encodings_to_test = [
    'ascii',
    'utf_8',
    'utf_16',
    'utf_32',
    'latin_1',
    'big5',
    'big5hkscs',
    'cp037',
    'cp273',
    'cp424',
    'cp437',
    'cp500',
    'cp720',
    'cp737',
    'cp775',
    'cp850',
    'cp852',
    'cp855',
    'cp856',
    'cp857',
    'cp858',
    'cp860',
    'cp861',
    'cp862',
    'cp863',
    'cp864',
    'cp865',
    'cp866',
    'cp869',
    'cp874',
    'cp875',
    'cp932',
    'cp949',
    'cp950',
    'cp1006',
    'cp1026',
    'cp1125',
    'cp1140',
    'cp1250',
    'cp1251',
    'cp1252',
    'cp1253',
    'cp1254',
    'cp1255',
    'cp1256',
    'cp1257',
    'cp1258',
    'cp65001',
    'euc_jp',
    'euc_jis_2004',
    'euc_jisx0213',
    'euc_kr',
    'gb2312',
    'gbk',
    'gb18030',
    'hz',
    'iso2022_jp',
    'iso2022_jp_1',
    'iso2022_jp_2',
    'iso2022_jp_2004',
    'iso2022_jp_3',
    'iso2022_jp_ext',
    'iso2022_kr',
    'iso8859_2',
    'iso8859_3',
    'iso8859_4',
    'iso8859_5',
    'iso8859_6',
    'iso8859_7',
    'iso8859_8',
    'iso8859_9',
    'iso8859_10',
    'iso8859_11',
    'iso8859_13',
    'iso8859_14',
    'iso8859_15',
    'iso8859_16',
    'johab',
    'koi8_r',
    'koi8_t',
    'koi8_u',
    'kz1048',
    'mac_cyrillic',
    'mac_greek',
    'mac_iceland',
    'mac_latin2',
    'mac_roman',
    'mac_turkish',
    'ptcp154',
    'shift_jis',
    'shift_jis_2004',
    'shift_jisx0213',
    'utf_32_be',
    'utf_32_le',
    'utf_16_be',
    'utf_16_le',
    'utf_7',
    'utf_8_sig',
    ]


def read_cue(file, verbose=False):
    """Parse the Cue sheet to get the desired info."""
    # Read the full Cue file.
    if(verbose):
        print(f'Parsing {file}...', flush=True)
    lines = None
    for encoding in encodings_to_test:
        try:
            with open(file, 'r', encoding=encoding) as f:
                lines = f.readlines()
            if(verbose):
                print(f'Parsed using "{encoding}" encoding.', flush=True)
            break
        except UnicodeError:
            pass

    if(lines is None):
        raise UnicodeError('Unable to find appropriate encoding for input file.')

    cue = {}
    cue['Files'] = {}
    # Line index. We don't use a for loop as we will
    # read multiple lines for information.
    i = 0
    try:
        while(True):
            # We have a FILE specification in the Cue sheet.
            if(lines[i].startswith('FILE')):
                # Get the filename.
                filename = lines[i].split('"')[1]
                # Now we will parse the tracks from the file.
                # Use a local variable name for clarity.
                file_details = {}
                # But store that variable in the cue sheet parse dictionary.
                cue['Files'][filename] = file_details
                # Create the Track entry to store tracks from the file.
                file_details['Tracks'] = {}
                # Start at the next line.
                i += 1
                # Use the Cue sheet indentation for sectioning. 2 spaces for
                # TRACK entries in the FILE entry.
                while(lines[i].startswith(' '*2)):
                    # Get rid of extra white space.
                    line = lines[i].strip()
                    # Handle TRACK entries.
                    if(line.startswith('TRACK')):
                        # Get the track number.
                        track = int(line.split()[1])
                        # Use a local variable name for clarity.
                        track_details = {}
                        # But store that variable in the cue sheet parse dictionary.
                        file_details['Tracks'][track] = track_details
                        # Create the INDEX dictionary to store track indices.
                        track_details['INDEX'] = {}
                        # Start at the next line.
                        i += 1
                        # Use the Cue sheet indentation for sectioning. 4 spaces
                        # for INDEX entries in the TRACK entry.
                        while(lines[i].startswith(' '*4)):
                            # Get rid of extra white space.
                            line = lines[i].strip()
                            # Find the index entries.
                            if(line.startswith('INDEX')):
                                # Remove the INDEX text and extra white space.
                                line = line[5:].strip()
                                # Get the INDEX number and the rest of the line.
                                # The rest of the line should be the time information.
                                key, value = line.split(None, 1)
                                # Store the time information for this index.
                                track_details['INDEX'][int(key)] = value.strip().replace('"', '')
                                i += 1
                            else:
                                # Store all the other entries as text. Use the first
                                # word as the access key.
                                key, value = line.split(None, 1)
                                # Also remove quotes from track names and similar.
                                track_details[key] = value.strip().replace('"', '')
                                i += 1
                    else:
                        # Store all the other entries as text. Use the first
                        # word as the access key.
                        key, value = lines[i].split(None, 1)
                        # Also remove quotes from track names and similar.
                        file_details[key] = value.strip().replace('"', '')
                        i += 1
            else:
                # Store all the other entries as text. Use the first
                # word as the access key.
                key, value = lines[i].split(None, 1)
                # Also remove quotes from track names and similar.
                cue[key] = value.strip().replace('"', '')
                i += 1
    except IndexError:
        # We're done.
        pass
    return cue


# ── Constants ──────────────────────────────────────────────────────

# Cue sheet time format: MM:SS:FF where FF = frames at 75 fps.
CUE_FRAMES_PER_SECOND = 75
SECONDS_PER_MINUTE = 60
CUE_END_OF_FILE = '-1'

# File permissions: ensure read access for owner/group/other.
READ_PERMISSION_BITS = 0o444

# Track cache cleanup timing.
CACHE_IDLE_TIMEOUT_SECONDS = 86400  # 24 hours
CACHE_CLEANUP_POLL_SECONDS = 60

# WAV format constants.
WAV_MAGIC = b'RIFF'
WAV_FORMAT = b'WAVE'
WAV_RIFF_HEADER_SIZE = 8       # "RIFF" + 4-byte size
WAV_MIN_HEADER_SIZE = 44
WAV_DATA_CHUNK_ID = b'data'
WAV_DATA_SEARCH_START = 12     # skip past RIFF header + WAVE marker
WAV_DATA_SEARCH_LIMIT = 1024   # search range for data chunk
WAV_DATA_CHUNK_HEADER_SIZE = 8 # "data" + 4-byte size
# ffmpeg's default WAV codec is pcm_s16le regardless of source bit depth.
WAV_OUTPUT_BYTES_PER_SAMPLE = 2

# FLAC format constants.
FLAC_MAGIC = b'fLaC'
FLAC_MIN_HEADER_SIZE = 42      # magic(4) + block_header(4) + STREAMINFO(34)
FLAC_STREAMINFO_TYPE = 0
FLAC_BLOCK_HEADER_SIZE = 4
FLAC_METADATA_START = 4        # offset after magic
FLAC_LAST_BLOCK_FLAG = 0x80
FLAC_BLOCK_TYPE_MASK = 0x7F
# STREAMINFO field offsets (from start of file).
FLAC_SAMPLE_RATE_OFFSET = 18   # 20-bit field starts here
FLAC_TOTAL_SAMPLES_BYTE = 21   # 36-bit total_samples lower nibble starts here
FLAC_TOTAL_SAMPLES_OFFSET = 22 # lower 32 bits at bytes 22-25

# Uncompressed formats that have predictable output sizes.
UNCOMPRESSED_FORMATS = ('wav', 'pcm', 'aiff')


# ── Helpers ────────────────────────────────────────────────────────

def cue_time_to_seconds(time_str):
    """Convert a cue sheet timestamp (MM:SS:FF) to seconds.

    Returns None if the format is invalid.
    """
    parts = [int(x) for x in time_str.split(':')]
    if len(parts) != 3:
        return None
    minutes, seconds, frames = parts
    return minutes * SECONDS_PER_MINUTE + seconds + frames / CUE_FRAMES_PER_SECOND


def _patch_wav_header(data):
    """Fix RIFF and data chunk sizes in a WAV piped from ffmpeg.

    ffmpeg writes 0xFFFFFFFF for sizes when output is a pipe since it
    can't seek back. We patch them with the actual byte counts.
    """
    if len(data) <= WAV_MIN_HEADER_SIZE or data[:4] != WAV_MAGIC:
        return data
    data = bytearray(data)
    # RIFF chunk size = total file size minus the 8-byte RIFF header.
    struct.pack_into('<I', data, 4, len(data) - WAV_RIFF_HEADER_SIZE)
    # Find and patch the data chunk size.
    data_offset = data.find(WAV_DATA_CHUNK_ID, WAV_DATA_SEARCH_START,
                            min(len(data), WAV_DATA_SEARCH_LIMIT))
    if data_offset >= 0:
        struct.pack_into('<I', data, data_offset + 4,
                         len(data) - data_offset - WAV_DATA_CHUNK_HEADER_SIZE)
    return bytes(data)


def _patch_flac_header(data, duration_seconds):
    """Fix total_samples in the FLAC STREAMINFO block.

    ffmpeg writes 0 for total_samples when piping. We compute it from
    the sample rate (read from STREAMINFO) and the known track duration.
    """
    if len(data) <= FLAC_MIN_HEADER_SIZE or data[:4] != FLAC_MAGIC:
        return data
    # Read sample rate from STREAMINFO (20-bit field at bytes 18-20).
    sample_rate = (data[FLAC_SAMPLE_RATE_OFFSET] << 12 |
                   data[FLAC_SAMPLE_RATE_OFFSET + 1] << 4 |
                   (data[FLAC_SAMPLE_RATE_OFFSET + 2] >> 4))
    if sample_rate == 0:
        return data
    total_samples = int(duration_seconds * sample_rate)
    data = bytearray(data)
    # total_samples is a 36-bit field:
    #   byte 21 lower 4 bits = total_samples[35:32]
    #   bytes 22-25 = total_samples[31:0] (big-endian)
    # Preserve the upper 4 bits of byte 21 (bits-per-sample field).
    data[FLAC_TOTAL_SAMPLES_BYTE] = ((data[FLAC_TOTAL_SAMPLES_BYTE] & 0xF0) |
                                     ((total_samples >> 32) & 0x0F))
    struct.pack_into('>I', data, FLAC_TOTAL_SAMPLES_OFFSET,
                     total_samples & 0xFFFFFFFF)
    return bytes(data)


class FLACCue(fuse.LoggingMixIn, fuse.Operations):
    """FUSE filesystem to parse .cue files into separate tracks."""

    def __init__(self, root, mount, format='wav', use_tempfile=False,
                 cache_cue=True, cache_dir=None, cache_ttl=None, verbose=False):
        """Initialize the filesystem for the root path.

        Parameters
        ----------
        root : str
            The root directory mirrored by this filesystem.
        mount : str
            The mount point for this filesystem.
        format : str
            The output format for any extracted cue tracks.
            Most likely 'flac' or 'wav'.
        use_tempfile : bool
            If True, create a temporary file for the output
            of ffmpeg, allowing ffmpeg to fix header information
            and similar after encoding the track. Otherwise,
            use stdout from ffmpeg so we never need to write
            to disk.
        cache_cue : bool
            If True, cache parsed cue files. Otherwise, parse
            cue files every time the filesystem accesses them.
        cache_dir : str or None
            Directory to store decoded track cache files on disk.
            When None, decoded tracks are held in memory.
        cache_ttl : int or None
            Seconds to keep decoded tracks in cache after last access.
            Defaults to CACHE_IDLE_TIMEOUT_SECONDS.
        verbose : bool
            If True, print out extra information that may be useful
            for debugging.
        """
        self.root = os.path.realpath(root)
        self.mount = os.path.realpath(mount)
        self.rwlock = threading.RLock()
        self._open_subtracks = {}
        self._format = format
        self._verbose = verbose
        self._use_tempfile = use_tempfile
        # Disk cache for decoded tracks.
        self._cache_dir = cache_dir
        self._cache_ttl = cache_ttl if cache_ttl is not None else CACHE_IDLE_TIMEOUT_SECONDS
        if self._cache_dir:
            os.makedirs(self._cache_dir, exist_ok=True)
            # Clean stale cache files from previous runs.
            for f in os.listdir(self._cache_dir):
                try:
                    os.unlink(os.path.join(self._cache_dir, f))
                except OSError:
                    pass
        if(cache_cue):
            self._cue_cache = {}
            self._track_cache = {}
        # Start background thread to evict stale decoded tracks.
        cleanup = threading.Thread(target=self._cleanup_cache, daemon=True)
        cleanup.start()

    def __call__(self, op, path, *args, **pargs):
        """Transfer any call to this filesystem to include the root path."""
        return super(FLACCue, self).__call__(op, os.path.join(self.root, path), *args)

    def get_cue_files(self, cue_file, verbose=False):
        """Get details on the files referenced by the cue file.

        Parameters
        ----------
        cue_file : str
            The cue filename.
        verbose : bool (optional)
            If True, print out extra information on the parsed
            cue file.

        Returns
        -------
        to_add : dict
            Dictionary of human friendly filename for tracks
            indexing filenames for extracting the tracks from
            the raw audio files.
        meta : dict
            Dictionary of metadata for each file generated from
            the cue sheet. This is intended to pass to ffmpeg
            during processing to update the metadata in the
            output header.
        to_remove : list
            List of files referenced by the cue file. These are
            intended for removal from the directory listing.
        """
        unknown_tracks = 0
        try:
            if(cue_file in self._cue_cache):
                return self._cue_cache[cue_file]
        except (AttributeError, NameError, TypeError):
            # Cue cache disabled.
            pass
        info = read_cue(cue_file, verbose=verbose)
        to_remove = []
        to_add = {}
        meta = {}
        # Get all files mentioned in the Cue sheet.
        cuefiles = info['Files']
        # Get the album information.
        try:
            album = info['TITLE']
        except KeyError:
            album = 'Unknown'
        try:
            album_artist = info['PERFORMER']
        except KeyError:
            album_artist = ''
        if(album_artist == ''):
            # No listed album artist. Use the artist from the first
            # track of the first file.
            try:
                first_file = list(cuefiles.keys())[0]
                album_artist = cuefiles[first_file]['Tracks'][1]['PERFORMER']
            except KeyError:
                album_artist = 'Unknown'
        for file in cuefiles:
            # Get the full file path.
            full_file = os.path.join(os.path.dirname(cue_file), file)
            if(not os.path.exists(full_file)):
                continue

            # My cue files include "Disc 1", "Disc 2", and similar as the
            # final part of the title for multi-disk sets. Something like:
            # "Artist - Album Title Disc 3.cue"
            # The scanner is designed to pull disc information from this
            # and to group albums together.

            # Get the name of the cue file without the extension.
            # Split it for white space.
            try:
                file_details = os.path.splitext(file)[-2].split()
                # Check for disc numbering.
                if(file_details[-2] == 'Disc'):
                    disc = int(file_details[-1])
                else:
                    disc = 1
            except IndexError:
                disc = ''

            # Split into tracks.
            track_info = cuefiles[file]['Tracks']
            start_time = '00:00:00'
            end_time = '00:00:00'
            # Handle each track.
            for track in track_info:
                try:
                    title = track_info[track]['TITLE']
                except KeyError:
                    unknown_tracks += 1
                    title = f'Unknown {unknown_tracks}'
                try:
                    artist = track_info[track]['PERFORMER']
                except KeyError:
                    # No track artist specified. Use the album artist.
                    artist = album_artist
                try:
                    # Get the start time of the track.
                    start_time = track_info[track]['INDEX'][1]
                except KeyError:
                    # If none is listed, use the previous end time.
                    start_time = end_time
                try:
                    # Get the start time of the following track.
                    # Use this as the end time for the current track.
                    end_time = track_info[track+1]['INDEX'][1]
                except (IndexError, KeyError):
                    end_time = CUE_END_OF_FILE
                track_file = f'{artist} - {album} - {disc}{track:02d} {title}.{self._format}'
                track_file = track_file.replace('/', ' ')
                to_add[track_file] = full_file + f'.flaccuesplit.{start_time}.{end_time}.{self._format}'
                # A bit of a hack needed for ffmpeg interfacing.
                meta[track_file] = {'metadata:g:1': f'artist={artist}',
                                    'metadata:g:2': f'album={album}',
                                    'metadata:g:3': f'disc={disc}',
                                    'metadata:g:4': f'track={track}',
                                    'metadata:g:5': f'title={title}',
                                    }
            # Remove the FLAC file from the list to parse.
            to_remove.append(file)
        try:
            self._cue_cache[cue_file] = (to_add, meta, to_remove)
        except (AttributeError, NameError, TypeError):
            # Not using caching.
            pass
        return to_add, meta, to_remove

    def clean_path(self, path):
        """Get a file path for the FLAC file from a FLACCue path.

        Notes
        -----
        Files accessed through FLACCue will still read normally.
        We just need to trim off the song times.
        """
        if('.flaccuesplit.' in path):
            path, flaccue_details = path.split('.flaccuesplit.')
        if(not path.startswith(self.root)):
            # Add the root details.
            path = os.path.join(self.root, os.path.splitdrive(path)[1][1:])
        return path

    def find_cue_path(self, path, verbose=False):
        """Find the path necessary for extracting tracks using the cue sheets.

        Parameters
        ----------
        path : str
            The path to filter. If the file exists or already includes the
            flaccuesplit details, it is passed through directly. Otherwise,
            search the cue files in the path directory for tracks matching
            the path.
        verbose : bool (optional)
            If True, print any filename conversion details.

        Returns
        -------
        path : str
            A pathname that can be read from disk.
        meta : dict or None
            Metadata associated with the input path. Only provided
            when the path is created from a cue file.
        """
        meta = {}
        if('.flaccuesplit.' not in path and not os.path.exists(path)):
            try:
                path, meta = self._track_cache[path]
            except (AttributeError, NameError, TypeError, KeyError):
                # Not caching or not yet cached.
                raw_path = path
                dir_path = self.clean_path(os.path.dirname(path))
                files = os.listdir(dir_path)
                for cue_file in files:
                    if(os.path.splitext(cue_file)[1] == '.cue' and
                       os.path.isfile(os.path.join(dir_path, cue_file))):
                        try:
                            # Don't use verbose here. Overly spammy.
                            to_add, metadata, to_remove = self.get_cue_files(os.path.join(dir_path, cue_file))
                            base_path = os.path.basename(path)
                            if(base_path in to_add):
                                path = to_add[base_path]
                                meta = metadata[base_path]
                                break
                        except Exception:
                            print(f'Error parsing {cue_file}:', file=sys.stderr, flush=True)
                            import traceback
                            traceback.print_exc()
                try:
                    self._track_cache[raw_path] = (path, meta)
                except (AttributeError, NameError, TypeError):
                    # Not caching.
                    pass
                if(verbose):
                    print(f'{raw_path} -> {path}', flush=True)
        return path, meta

    def getattr(self, path, *args, **pargs):
        """Get the attributes of the file path.

        If it's one of the FLACCue paths, we need to adjust the file size to be
        appropriate for the shortened data.
        """
        original_path = path
        path, meta = self.find_cue_path(path)
        if('.flaccuesplit.' in path):
            try:
                raw_path = path
                path, flaccue_details = path.split('.flaccuesplit.')
                path = self.clean_path(path)
                times, extension = os.path.splitext(flaccue_details)
                # Get the info for the base file.
                st = os.lstat(path)
                toreturn = dict((key, getattr(st, key)) for key in (
                                'st_atime', 'st_ctime', 'st_gid', 'st_mode', 'st_mtime',
                                'st_nlink', 'st_size', 'st_uid'))
                # If the track has already been decoded, use its exact size.
                with self.rwlock:
                    if(original_path in self._open_subtracks and
                       self._open_subtracks[original_path]['CacheFile'] is not None):
                        toreturn['st_size'] = self._open_subtracks[original_path]['Size']
                        toreturn['st_mode'] = toreturn['st_mode'] | READ_PERMISSION_BITS
                        return toreturn
                # Estimate the file size before the track is decoded.
                # TagLib (used by Navidrome) validates that each RIFF
                # chunk's declared size fits within stat size — if our
                # estimate is even 1 byte too small, TagLib skips the
                # data chunk and reports duration = 0.  We therefore
                # *overestimate*: raw PCM + WAV header + generous
                # allowance for the LIST/INFO metadata chunk that
                # ffmpeg writes.  With direct_io enabled the kernel
                # will not pad reads to match this size.
                f = mutagen.File(path)
                start, end = times.split('.')
                start_time = cue_time_to_seconds(start) or 0
                end_time = cue_time_to_seconds(end) or f.info.length
                duration = end_time - start_time
                if self._format in UNCOMPRESSED_FORMATS:
                    # ffmpeg outputs pcm_s16le (2 bytes/sample) for WAV
                    # regardless of source bit depth (e.g. 24-bit FLAC →
                    # 16-bit WAV).  Use the output format's bytes-per-
                    # sample, not the source file's, for the estimate.
                    pcm_size = int(duration *
                                   f.info.channels *
                                   WAV_OUTPUT_BYTES_PER_SAMPLE *
                                   f.info.sample_rate)
                    # 44 bytes for the standard WAV header (RIFF + fmt + data
                    # chunk headers) plus 4096 bytes to cover the variable-
                    # length LIST/INFO metadata chunk that ffmpeg appends.
                    pcm_size += WAV_MIN_HEADER_SIZE + 4096
                else:
                    pcm_size = int(duration *
                                   f.info.channels *
                                   (f.info.bits_per_sample / 8) *
                                   f.info.sample_rate)
                toreturn['st_size'] = pcm_size
                # Ensure the mode shows the file as readable.
                toreturn['st_mode'] = toreturn['st_mode'] | READ_PERMISSION_BITS
                return toreturn
            except Exception:
                print(f'Error getting attributes for {raw_path}: {sys.exc_info()[1]}',
                      file=sys.stderr, flush=True)
                import traceback
                traceback.print_exc()
        # Otherwise, just get the normal info.
        path = self.clean_path(path)
        st = os.lstat(path)
        toreturn = dict((key, getattr(st, key)) for key in (
            'st_atime', 'st_ctime', 'st_gid', 'st_mode', 'st_mtime',
            'st_nlink', 'st_size', 'st_uid'))
        # Ensure the mode shows the file as readable.
        toreturn['st_mode'] = toreturn['st_mode'] | READ_PERMISSION_BITS
        return toreturn

    def _estimate_wav_size(self, source_path, start_time, end_time):
        """Estimate the WAV file size for a track, matching getattr().

        Returns the same value that getattr() uses for st_size so that
        decoded data can be padded to match.
        """
        f = mutagen.File(source_path)
        duration = end_time - start_time
        if self._format in UNCOMPRESSED_FORMATS:
            size = int(duration *
                       f.info.channels *
                       WAV_OUTPUT_BYTES_PER_SAMPLE *
                       f.info.sample_rate)
            size += WAV_MIN_HEADER_SIZE + 4096
        else:
            size = int(duration *
                       f.info.channels *
                       (f.info.bits_per_sample / 8) *
                       f.info.sample_rate)
        return size

    def _cache_path(self, raw_path):
        """Return a unique cache file path for a given track path."""
        h = hashlib.md5(raw_path.encode('utf-8')).hexdigest()
        return os.path.join(self._cache_dir, h + '.' + self._format)

    def _decode_track(self, raw_path, source_path, start_time, end_time, meta):
        """Decode a cue track via ffmpeg and cache to disk.

        Returns the size in bytes of the decoded audio.  If the track
        is already cached the decode is skipped.
        """
        # Fast path: already decoded and cached on disk.
        with self.rwlock:
            if(raw_path in self._open_subtracks and
               self._open_subtracks[raw_path]['CacheFile'] is not None):
                self._open_subtracks[raw_path]['Last Access'] = time.time()
                return self._open_subtracks[raw_path]['Size']

        # Mark as in-progress so concurrent callers wait.
        need_decode = False
        with self.rwlock:
            if(raw_path not in self._open_subtracks):
                self._open_subtracks[raw_path] = {'Positions': {},
                                                   'Last Access': time.time(),
                                                   'CacheFile': None,
                                                   'Size': 0}
                need_decode = True

        if(need_decode):
            if(self._verbose):
                print(f'Loading {raw_path}...', flush=True)
            track = ffmpeg.input(source_path)
            try:
                output = track.output('pipe:', ss=start_time, to=end_time,
                                      format=self._format, compression_level=0,
                                      **meta)
            except TypeError:
                output = track.output('pipe:', ss=start_time, to=end_time,
                                      format=self._format, **meta)
            data, _ = output.run(capture_stdout=True)
            # Pad WAV data to match the stat size from getattr().
            if self._format in UNCOMPRESSED_FORMATS:
                try:
                    target = self._estimate_wav_size(
                        source_path, start_time, end_time)
                    if len(data) < target:
                        data = data + b'\x00' * (target - len(data))
                except Exception:
                    pass
            data = _patch_wav_header(data)
            data = _patch_flac_header(data, end_time - start_time)
            size = len(data)
            if self._cache_dir:
                # Write to disk cache file.
                cache_file = self._cache_path(raw_path)
                with open(cache_file, 'wb') as f:
                    f.write(data)
                del data
            else:
                # No disk cache — hold in memory.
                cache_file = data

            with self.rwlock:
                self._open_subtracks[raw_path]['Last Access'] = time.time()
                self._open_subtracks[raw_path]['CacheFile'] = cache_file
                self._open_subtracks[raw_path]['Size'] = size
            if(self._verbose):
                where = 'disk' if self._cache_dir else 'memory'
                print(f'{raw_path} cached to {where} ({size} bytes).', flush=True)
        else:
            # Another caller is already decoding — wait for it.
            while(True):
                with self.rwlock:
                    if(self._open_subtracks[raw_path]['CacheFile'] is not None):
                        break
                time.sleep(0.1)

        with self.rwlock:
            return self._open_subtracks[raw_path]['Size']

    def _cleanup_cache(self):
        """Background thread: evict decoded tracks idle for too long."""
        poll = max(CACHE_CLEANUP_POLL_SECONDS, self._cache_ttl // 10)
        while True:
            time.sleep(poll)
            now = time.time()
            to_delete = []
            with self.rwlock:
                stale = [p for p, entry in self._open_subtracks.items()
                         if len(entry['Positions']) == 0 and
                         now - entry['Last Access'] > self._cache_ttl]
                for p in stale:
                    cache_file = self._open_subtracks[p].get('CacheFile')
                    if isinstance(cache_file, str) and cache_file:
                        to_delete.append(cache_file)
                    del self._open_subtracks[p]
                    if self._verbose:
                        print(f'{p} evicted from cache.', flush=True)
            # Delete disk files outside the lock.
            for f in to_delete:
                try:
                    os.unlink(f)
                except OSError:
                    pass

    def open(self, path, fi, *args, **pargs):
        """Open the specified path."""
        flags = fi.flags
        # We don't want FLACCue messing with actual data.
        # Only allow Read-Only access.
        if(flags & (os.O_WRONLY | os.O_RDWR)):
            raise fuse.FuseOSError(errno.EROFS)
        raw_path = path
        path, meta = self.find_cue_path(path, verbose=self._verbose)
        # Handle the FLACCue files.
        if('.flaccuesplit.' in path):
            path, flaccue_details = path.split('.flaccuesplit.')
            path = self.clean_path(path)
            times, extension = os.path.splitext(flaccue_details)

            start, end = times.split('.')
            start_time = cue_time_to_seconds(start) or 0
            end_time = cue_time_to_seconds(end) or mutagen.File(path).info.length

            # Use direct_io for virtual tracks so the kernel doesn't
            # pad reads with zeros based on the (estimated) stat size.
            fi.direct_io = 1

            fd = os.open(path, flags)
            fi.fh = fd

            # Decode (or wait for a concurrent decode triggered by getattr).
            self._decode_track(raw_path, path, start_time, end_time, meta)

            with self.rwlock:
                self._open_subtracks[raw_path]['Positions'][fd] = 0

            return 0
        else:
            # With any other file, just pass it along normally.
            # This allows FLAC files to be read with a FLACCue path.
            # Note that you do not want to run this as root as this will
            # give anyone read access to any file.
            fi.fh = os.open(self.clean_path(path), flags)
            return 0

    def read(self, path, size, offset, fi, *args, **pargs):
        """Read data from the path."""
        fh = fi.fh
        with self.rwlock:
            if(path in self._open_subtracks):
                real = False
                # Update the last accessed time.
                self._open_subtracks[path]['Last Access'] = time.time()
                # Store the requested offset.
                self._open_subtracks[path]['Positions'][fh] = offset
            else:
                real = True
        if(real):
            # For all non-FLACCue files, just access it normally.
            os.lseek(fh, offset, 0)
            return os.read(fh, size)
        # Read from cache.
        with self.rwlock:
            self._open_subtracks[path]['Last Access'] = time.time()
            cache_ref = self._open_subtracks[path]['CacheFile']
            cached_size = self._open_subtracks[path]['Size']
        if(cache_ref is None or offset >= cached_size):
            return b''
        if isinstance(cache_ref, str):
            # Disk cache — read from file.
            with open(cache_ref, 'rb') as cf:
                cf.seek(offset)
                return cf.read(size)
        else:
            # In-memory cache (bytes).
            return cache_ref[offset:offset+size]

    def readdir(self, path, fh, *args, **pargs):
        """Read the contents of the directory."""
        path = self.clean_path(path)
        files = [f for f in os.listdir(path) if f != '@eaDir']
        i = 0
        while(i < len(files)):
            full = os.path.join(path, files[i])
            if(os.path.splitext(files[i])[1] == '.cue' and os.path.isfile(full)):
                cue_file = files.pop(i)
                try:
                    to_add, meta, to_remove = self.get_cue_files(
                        os.path.join(path, cue_file), verbose=self._verbose)
                    files.extend(to_add.keys())
                    for f in to_remove:
                        files.remove(f)
                except Exception:
                    print(f'Error parsing {cue_file}:', file=sys.stderr, flush=True)
                    import traceback
                    traceback.print_exc()
            else:
                i += 1

        return ['.', '..'] + files

    def release(self, path, fi, *args, **pargs):
        """Release the file handle."""
        fh = fi.fh
        with(self.rwlock):
            # If we're closing a FLACCue file...
            if(path in self._open_subtracks):
                # Delete the file handle from the stored list.
                self._open_subtracks[path]['Positions'].pop(fh, None)
                # Keep cache alive — background thread will clean up
                # stale entries after CACHE_IDLE_TIMEOUT_SECONDS.
                self._open_subtracks[path]['Last Access'] = time.time()
                if(self._verbose and
                   len(self._open_subtracks[path]['Positions']) == 0):
                    print(f'{path} closed (cached).', flush=True)
        # Close the OS reference to the file.
        return os.close(fh)

    def statfs(self, path, *args, **pargs):
        """Get the dictionary of filesystem stats."""
        path, meta = self.find_cue_path(path)
        path = self.clean_path(path)
        stv = os.statvfs(path)
        return dict((key, getattr(stv, key)) for key in (
            'f_bavail', 'f_bfree', 'f_blocks', 'f_bsize', 'f_favail',
            'f_ffree', 'f_files', 'f_flag', 'f_frsize', 'f_namemax'))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('root', help='The location to replicate with .cue parsing.')
    parser.add_argument('mount', help='The location to mount the FUSE filesystem.')
    # TODO: FLAC output format is broken — getattr() size estimate uses
    # raw PCM formula which doesn't match actual compressed size, causing
    # TagLib to report duration=0. Fix requires predicting compressed size
    # or a two-pass approach. Only WAV is supported for now.
    parser.add_argument('-f', '--format',
                        dest='format', type=str,
                        default='wav', choices=['wav'],
                        help='The audio file format to use for the split files. '
                             'Only wav is currently supported.')
    parser.add_argument('-v', '--verbose',
                        dest='verbose', action='store_true',
                        help='Whether to print verbose messages.')
    parser.add_argument('--cache-dir',
                        dest='cache_dir', type=str, default=None,
                        help='Directory for decoded track cache files on disk. '
                             'Without this flag, decoded tracks are held in memory.')
    parser.add_argument('--cache-ttl',
                        dest='cache_ttl', type=int, default=None,
                        help='Seconds to keep decoded tracks cached after last access '
                             f'(default: {CACHE_IDLE_TIMEOUT_SECONDS}).')
    args = parser.parse_args()

    fuse_obj = fuse.FUSE(FLACCue(args.root, args.mount, format=args.format,
                                  cache_dir=args.cache_dir, cache_ttl=args.cache_ttl,
                                  verbose=args.verbose),
                         args.mount, foreground=True, allow_other=True,
                         raw_fi=True)
