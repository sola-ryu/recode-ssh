# recode-ssh

Recompress remote videos with this Mac, using HEVC and measured sample quality.
No Python dependencies. Nothing is installed on the remote server.

```sh
# Run directly; optional installation instructions follow below.
python3 recode_ssh.py probe 'nas:/media/movie.mkv'
python3 recode_ssh.py benchmark '/path/to/local/sample.mkv'
python3 recode_ssh.py benchmark 'nas:/media/movie.mkv'
python3 recode_ssh.py recode 'nas:/media/movie.mkv'
```

The default creates `/media/movie.hevc.mkv` and **keeps the original**. For MP4
and MOV inputs, the new file keeps that container and extension. Other supported
inputs become MKV. Quote paths containing spaces or shell characters.

To install the `recode-ssh` command in a local environment:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
.venv/bin/recode-ssh --help
```

```sh
# Recurse through a directory, one file at a time. Existing *.hevc.* outputs are skipped.
python3 recode_ssh.py recode 'nas:/media/shows' --recursive

# Replace an MKV, MP4, or MOV in place. This explicitly removes the original.
python3 recode_ssh.py recode 'nas:/media/movie.mp4' --replace

# Publish the new filename, then delete the old file (also works for AVI, TS, etc.).
python3 recode_ssh.py recode 'nas:/media/movie.avi' --delete-original

# Require hardware, or permit software only within 3x the hardware sample encode time.
python3 recode_ssh.py recode 'nas:/media/movie.mkv' --encoder videotoolbox
python3 recode_ssh.py recode 'nas:/media/movie.mkv' --encoder compare --max-slowdown 3

# Stricter quality, longer samples, local scratch on an external disk.
python3 recode_ssh.py recode 'nas:/media/movie.mkv' \
  --min-vmaf 97 --sample-seconds 12 --min-savings 10 --work-dir /Volumes/Scratch
```

## Requirements

- Local: Python 3.10+, SSH, FFmpeg/ffprobe with `hevc_videotoolbox`, `libx265`,
  `ffv1`, and the `libvmaf` filter. Apple Silicon is required for VideoToolbox's
  constant quality mode. These are available on the Mac used to develop this tool.
- Remote: Python 3.10+, ffprobe, a POSIX login shell, and SSH access. Use an SSH
  config alias to configure ports, keys, jump hosts, etc. SSH runs in batch mode;
  first verify `ssh nas 'python3 --version; ffprobe -version'` works without a prompt.
- An absolute remote path, e.g. `user@server:/srv/media`. IPv6 hosts can use an SSH alias.
- Enough local scratch for the downloaded source, full output, and lossless sample
  clips. Large 4K samples can consume several GB. The early disk check requires
  twice the input size; this is a lower bound, not a reservation or upper bound.
- Remote free space for the complete new file alongside the original until publication.

## Selection and validation

1. Run ffprobe remotely before transferring. Reject unsupported media rather than
   silently lose important format features. Download the input and verify SHA-256.
2. Extract up to three lossless six-second samples distributed across the file.
3. Try `libx265` (preset `medium`) at CRF 28, 24, 20, 16, 12. With `--encoder videotoolbox`
   or `compare`, hardware `hevc_videotoolbox` (`-allow_sw 0`) is tried at quality 50, 60, 70, 80, 90.
   Find a setting
   whose **mean VMAF is at least 95 in every sample**, then bisect the last failing
   and passing settings down to one quality unit. This avoids a coarse quality
   step producing an unnecessarily large file or biasing the encoder comparison.
4. Time a separate 30-second encode from the actual source for each encoder's
   smallest passing setting (short files use their full length). This reduces the
   effect of startup overhead and uses the real input decoder. Select the smaller
   passing sample set. Software is eligible if its timing encode is at most 5x
   the passing hardware encode time. If hardware fails
   or cannot reach the quality target, passing software is eligible independently.
   `--encoder x265` or `--encoder videotoolbox` tests only the chosen encoder.
5. Encode the full video. Copy all audio, subtitle, attachment, and other streams;
   preserve chapters and metadata through FFmpeg's mapping. Keep resolution and
   bit depth. Refuse outputs that don't save at least 5% of the entire file size.
6. Check stream structure, copied codecs, languages/titles, dispositions, chapters,
   duration, dimensions, pixel format, and color tags. Decode the full output's
   audio/video with errors treated as failures. Recheck the same sample windows
   from the full output against the lossless references.
7. Upload to a unique private file in the source directory, verify SHA-256, and
   recheck the original's identity and checksum. Publish atomically. New filenames
   never overwrite an existing file. Delete the original only when explicitly requested.

`benchmark` keeps the references, encoded samples, and `report.json` for visual
inspection; it never uploads or deletes anything. It accepts local or remote
**files**. `probe` and `recode` also accept directories (nonrecursive unless `-r`).
`probe` prints the remote ffprobe JSON and does not transfer video data.

Successful/skipped `recode` jobs remove local scratch unless `--keep-work` is set.
Failures retain scratch and print its location. If publication fails after upload,
the log identifies the remote `.recode-ssh-*.partial` file; it is never treated as a
finished video. Inspect the destination before retrying an interrupted publication:
an SSH disconnect can leave the client unsure whether the server completed it.
Directory jobs continue after file failures and exit nonzero if any failed.
Sources whose output filename already exists are skipped before downloading.

## Limits

This is a finite sample search, not a proof of maximum compression or perceptually
identical quality. VMAF is a heuristic, and sampling can miss a difficult scene.
Review retained samples with your own content before using destructive modes.
`--min-vmaf` controls the target; increasing it generally uses more space. The two
quality scales are unrelated. Timings include encoder startup, exclude transfers,
sample extraction, and scoring, and can mispredict long-file performance.

The first version handles one progressive SDR 8/10-bit 4:2:0 video stream.
It refuses known HDR, Dolby Vision, interlacing, rotation, embedded closed captions, cover art/multiple video
streams, and other pixel formats. Unsupported stream/container combinations fail
without dropping streams. HDR tone mapping, AV1, quality-model selection, resume,
and parallel processing are intentionally omitted. Remuxing can alter nonessential
container metadata. Validate playback on your intended HEVC player.

Use idle, completed source files. The tool checks for changes, but another program
can still race the final check and rename/unlink; external writers must be stopped.
The server/filesystem must support hard links, atomic rename, and directory fsync.
Publishing preserves Unix permission bits, but not the original inode, ownership,
ACLs, extended attributes, timestamps, or hard-link relationships. Destructive modes
remove the original with no backup; keep mode is the default for this reason.

## Measured examples on this Mac

First ten minutes of two sample files, with very different input, all audio and
subtitles copied. All four outputs passed stream validation and a mean VMAF of
at least 95 in each of the three checked windows. Times measure encoding and
muxing, excluding quality scoring and transfers.

| Clip | Encoder / quality | Input → output | Space change | Encode time |
| --- | --- | --- | --- | --- |
| Video A, 720p | VideoToolbox 75 | 88.9 → 132.4 MiB | 49% larger | 22 s |
| Video A, 720p | x265 CRF 19 | 88.9 → 99.5 MiB | 12% larger | 137 s |
| Video B, 576p | VideoToolbox 63 | 149.1 → 120.5 MiB | 19% saved | 17 s |
| Video B, 576p | x265 CRF 25 | 149.1 → 84.1 MiB | 44% saved | 146 s |

Video A should be skipped at this quality target. For Video B, software saves
more space but takes nearly 9x as long; `--encoder compare` applies the 5x policy (hardware wins here);
the default x265 favors compression over speed.
The hidden incomplete download was not tested. Original files were left untouched.
Local reports and encoded excerpts are retained in the ignored `benchmarks/` directory.
A separate temporary fixture also passed a real probe/download/encode/upload/
publication round trip on `kanade`; that remote test directory was removed afterward.

## Checks

```sh
python3 -m unittest discover -s tests -v
RECODE_INTEGRATION=1 python3 -m unittest discover -s tests -v
```

The opt-in integration checks generate short SDR clips, exercise both real local
encoders and VMAF, then download/upload/publish using a local shell standing in
for SSH. They check original retention, actual size savings, final quality,
10-bit MP4 replacement, timestamp precision, and metric alignment despite rounding.
The smaller tests cover quality selection, stream validation, hostile path quoting,
checksum failures, changed sources, publication modes, and collision protection.

FFmpeg references: [stream mapping and encoding](https://ffmpeg.org/ffmpeg.html),
[VMAF filter](https://ffmpeg.org/ffmpeg-filters.html#libvmaf), and
[VideoToolbox implementation](https://ffmpeg.org/doxygen/8.1/videotoolboxenc_8c.html).
The local `ffmpeg -h encoder=hevc_videotoolbox` is authoritative for installed options.
