#!/usr/bin/env python3
"""Probe, benchmark, and safely recompress videos over SSH."""

import argparse
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import recode_remote


REMOTE_SCRIPT = Path(recode_remote.__file__).read_text()
FFMPEG = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n"]
# Measured on 3 H.264 sources: VideoToolbox only saves space at q~50-65 (size doubles per +5 above 65),
# and x265 medium is smaller at equal VMAF, so x265 is the default and VideoToolbox is opt-in.
QUALITIES = {"videotoolbox": (50, 60, 70, 80, 90), "x265": (28, 24, 20, 16, 12)}


def log(message):
    print(message, file=sys.stderr, flush=True)


def run(command, **kwargs):
    result = subprocess.run(command, stderr=subprocess.PIPE, check=False, **kwargs)
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise ValueError(f"{command[0]} failed ({result.returncode}): {error[-6000:]}")
    return result


def remote_target(value):
    match = re.fullmatch(r"([A-Za-z0-9_][A-Za-z0-9_.@-]*):(/.*)", value, re.DOTALL)
    if not match:
        raise ValueError("Use HOST:/absolute/path (SSH config aliases and user@host work)")
    return match.groups()


def remote(host, action, path, *args, stdin=None, stdout=subprocess.PIPE):
    command = ["python3", "-c", REMOTE_SCRIPT, action, str(path), *map(str, args)]
    # SSH always invokes the remote shell; quote every argument, including filenames.
    return run(["ssh", "-T", "-o", "BatchMode=yes", "--", host, shlex.join(command)],
               stdin=stdin, stdout=stdout)


def remote_json(host, action, path, *args):
    return json.loads(remote(host, action, path, *args).stdout)


def duration(info):
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
    value = float(video.get("duration") or info.get("format", {}).get("duration", 0))
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Video must have a known positive duration")
    return value


def video_info(info):
    videos = [s for s in info["streams"] if s["codec_type"] == "video"]
    if len(videos) != 1 or videos[0].get("disposition", {}).get("attached_pic"):
        raise ValueError("Only one video stream is supported; cover art/multiple angles need manual handling")
    video = videos[0]
    if video.get("closed_captions", 0):
        raise ValueError("Embedded closed captions need manual handling")
    if video.get("pix_fmt") not in {"yuv420p", "yuvj420p", "yuv420p10le"}:
        raise ValueError("Only 8/10-bit 4:2:0 video is supported; refusing a lossy pixel-format conversion")
    if video.get("field_order", "unknown") not in {"progressive", "unknown"}:
        raise ValueError("Interlaced video needs manual handling")
    if video.get("color_transfer") in {"smpte2084", "arib-std-b67"}:
        raise ValueError("HDR needs a separate quality/metadata workflow; refusing to alter it")
    for side in video.get("side_data_list", []):
        kind = side.get("side_data_type", "").lower()
        if any(word in kind for word in ("dovi", "dolby", "mastering", "content light", "hdr")):
            raise ValueError("HDR/Dolby Vision metadata needs manual handling")
        if side.get("rotation", 0):
            raise ValueError("Rotated video needs manual handling")
    if int(video.get("tags", {}).get("rotate", "0")) % 360:
        raise ValueError("Rotated video needs manual handling")
    if min(video.get("width", 0), video.get("height", 0)) <= 0:
        raise ValueError("Invalid video dimensions")
    duration(info)
    return video


def encoder_options(encoder, quality, video):
    ten_bit = video["pix_fmt"] == "yuv420p10le"
    if encoder == "videotoolbox":
        return ["-c:v:0", "hevc_videotoolbox", "-allow_sw", "0", "-b:v:0", "0",
                "-q:v:0", str(quality), "-prio_speed", "0", "-pix_fmt:v:0", "p010le" if ten_bit else "yuv420p"]
    return ["-c:v:0", "libx265", "-preset:v:0", "medium", "-crf:v:0", str(quality),
            "-x265-params", "log-level=error", "-pix_fmt:v:0", "yuv420p10le" if ten_bit else "yuv420p"]


def encode(source, output, encoder, quality, video):
    command = FFMPEG + ["-noautorotate", "-i", str(source), "-map", "0", "-map_metadata", "0",
                        "-map_chapters", "0", "-c", "copy"]
    command += encoder_options(encoder, quality, video) + ["-fps_mode:v:0", "passthrough", "-enc_time_base:v:0", "demux"]
    if output.suffix.lower() in {".mp4", ".mov"}:
        command += ["-tag:v:0", "hvc1", "-movflags", "+faststart"]
    start = time.monotonic()
    run(command + [str(output)], stdout=subprocess.DEVNULL)
    return time.monotonic() - start


def extract(source, output, start, seconds):
    run(FFMPEG + ["-ss", str(start), "-noautorotate", "-i", str(source), "-t", str(seconds),
                  "-map", "0:v:0", "-c:v", "ffv1", "-level", "3", "-fps_mode", "passthrough",
                  "-enc_time_base:v:0", "demux", str(output)],
        stdout=subprocess.DEVNULL)


def frame_count(path):
    result = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
                  "-show_entries", "stream=nb_read_frames", "-of", "json", str(path)], stdout=subprocess.PIPE)
    return int(json.loads(result.stdout)["streams"][0]["nb_read_frames"])


def vmaf(reference, encoded, work):
    expected = frame_count(reference)
    if expected <= 0 or frame_count(encoded) != expected:
        raise ValueError("Sample frame counts differ; refusing an unreliable quality comparison")
    metric = work / "vmaf.json"
    metric.unlink(missing_ok=True)
    graph = ("[0:v]settb=AVTB,setpts=PTS-STARTPTS[d];"
             "[1:v]settb=AVTB,setpts=PTS-STARTPTS[r];"
             "[d][r]libvmaf=log_fmt=json:log_path=vmaf.json:n_threads=4:ts_sync_mode=nearest")
    run(FFMPEG + ["-i", str(encoded), "-i", str(reference), "-lavfi", graph, "-an", "-f", "null", "-"],
        stdout=subprocess.DEVNULL, cwd=work)
    result = json.loads(metric.read_text())
    score = float(result["pooled_metrics"]["vmaf"]["mean"])
    if len(result["frames"]) != expected or not math.isfinite(score):
        raise ValueError("Incomplete VMAF comparison")
    return score


def sample_windows(total, seconds):
    length = min(total, seconds)
    # shortcut: three windows can miss difficult scenes; add more windows when content varies widely.
    starts = sorted({round((total - length) * fraction, 6) for fraction in (0.15, 0.5, 0.85)})
    return [(start, length) for start in starts]


def choose(results, max_slowdown):
    passing = []
    for encoder in QUALITIES:
        candidates = [r for r in results if r["passed"] and r["encoder"] == encoder]
        if candidates:
            passing.append(min(candidates, key=lambda r: r["bytes"]))
    hardware = next((r for r in passing if r["encoder"] == "videotoolbox"), None)
    eligible = [r for r in passing if not hardware or r["encoder"] == "videotoolbox"
                or r.get("speed_seconds", r["seconds"]) <= hardware.get("speed_seconds", hardware["seconds"]) * max_slowdown]
    return min(eligible, key=lambda r: r["bytes"]) if eligible else None


def benchmark(source, info, work, args):
    video = video_info(info)
    windows = sample_windows(duration(info), args.sample_seconds)
    references = []
    for index, (start, seconds) in enumerate(windows):
        output = work / f"reference-{index}.mkv"
        extract(source, output, start, seconds)
        references.append(output)
    encoders = list(QUALITIES) if args.encoder == "compare" else [args.encoder]
    results = []
    errors = {}
    for encoder in encoders:
        pending = list(QUALITIES[encoder])
        failed_quality = passed_quality = None
        while pending:
            quality = pending.pop(0)
            files, scores, elapsed = [], [], 0
            try:
                for index, reference in enumerate(references):
                    output = work / f"{encoder}-{quality}-{index}.mkv"
                    elapsed += encode(reference, output, encoder, quality, video)
                    scores.append(vmaf(reference, output, work))
                    files.append(output)
            except ValueError as exc:
                errors[encoder] = str(exc)
                log(f"{encoder}: {exc}")
                break
            result = {"encoder": encoder, "quality": quality, "bytes": sum(f.stat().st_size for f in files),
                      "seconds": elapsed, "vmaf": scores, "passed": min(scores) >= args.min_vmaf,
                      "files": [str(f) for f in files]}
            results.append(result)
            log(f"{encoder:12} quality={quality:2}  {result['bytes'] / 1024:.0f} KiB  "
                f"{elapsed:.2f}s  VMAF min={min(scores):.2f}  {'pass' if result['passed'] else 'fail'}")
            if result["passed"]:
                passed_quality = quality
            else:
                failed_quality = quality
            if passed_quality is not None:
                if failed_quality is None or abs(passed_quality - failed_quality) <= 1:
                    break
                pending = [(passed_quality + failed_quality) // 2]
    speed_length = min(30, duration(info))
    speed_start = min(windows[len(windows) // 2][0], duration(info) - speed_length)
    for encoder in encoders:
        passing = [r for r in results if r["encoder"] == encoder and r["passed"]]
        if not passing:
            continue
        best = min(passing, key=lambda r: r["bytes"])
        started = time.monotonic()
        run(FFMPEG + ["-ss", str(speed_start), "-noautorotate", "-i", str(source), "-t", str(speed_length),
                      "-map", "0:v:0"] + encoder_options(encoder, best["quality"], video) +
            ["-fps_mode", "passthrough", "-enc_time_base", "demux", str(work / f"speed-{encoder}.mkv")],
            stdout=subprocess.DEVNULL)
        best["speed_seconds"] = time.monotonic() - started
        log(f"{encoder}: {speed_length:g}s timing sample encoded in {best['speed_seconds']:.2f}s")
    selected = choose(results, args.max_slowdown)
    report = {"source": str(source), "windows": windows, "min_vmaf": args.min_vmaf,
              "max_slowdown": args.max_slowdown, "speed_sample_duration": speed_length,
              "results": results, "errors": errors, "selected": selected}
    (work / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    if selected:
        log(f"Selected {selected['encoder']} quality={selected['quality']}")
    return report


def validate_output(source_info, output_info):
    source_video, output_video = video_info(source_info), video_info(output_info)
    for key in ("width", "height", "sample_aspect_ratio", "color_transfer", "color_primaries", "color_space", "color_range"):
        expected = source_video.get(key)
        if expected not in (None, "unknown") and output_video.get(key) != expected:
            raise ValueError("Output video changed " + key)
    if output_video["codec_name"] != "hevc" or source_video["pix_fmt"].replace("yuvj", "yuv") != output_video["pix_fmt"]:
        raise ValueError("Output codec/bit depth differs from the plan")
    before, after = source_info["streams"], output_info["streams"]
    if len(before) != len(after):
        raise ValueError("Output lost streams")
    for original, encoded in zip(before, after):
        if original["codec_type"] != encoded["codec_type"]:
            raise ValueError("Output stream order/type changed")
        if original["codec_type"] != "video":
            for key in ("codec_name", "channels", "sample_rate"):
                if original.get(key) != encoded.get(key):
                    raise ValueError("A copied stream changed " + key)
        for key in ("language", "title"):
            if key in original.get("tags", {}) and original["tags"][key] != encoded.get("tags", {}).get(key):
                raise ValueError("Output lost stream " + key)
        if ({k for k, enabled in original.get("disposition", {}).items() if enabled} !=
                {k for k, enabled in encoded.get("disposition", {}).items() if enabled}):
            raise ValueError("Output changed stream dispositions")
    a, b = source_info.get("chapters", []), output_info.get("chapters", [])
    if len(a) != len(b):
        raise ValueError("Output lost chapters")
    for original, encoded in zip(a, b):
        if (original.get("tags", {}) != encoded.get("tags", {}) or
                any(abs(float(original[k]) - float(encoded[k])) > 0.1 for k in ("start_time", "end_time"))):
            raise ValueError("Output changed chapters")
    if abs(duration(source_info) - duration(output_info)) > max(0.25, duration(source_info) * 0.001):
        raise ValueError("Output duration differs from the source")


def output_path(path, replace):
    source = PurePosixPath(path)
    suffix = source.suffix.lower()
    if replace:
        if suffix not in {".mkv", ".mp4", ".mov"}:
            raise ValueError("--replace supports MKV, MP4, MOV; use --delete-original for other containers")
        return path
    return str(source.with_name(source.stem + ".hevc" + (suffix if suffix in {".mkv", ".mp4", ".mov"} else ".mkv")))


def workspace(args):
    if args.work_dir:
        args.work_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="recode-ssh-", dir=args.work_dir)).resolve()
    os.chmod(work, 0o700)
    log(f"Working directory: {work}")
    return work


def download(host, path, work):
    state = remote_json(host, "inspect", path)
    video_info(state["probe"])
    size = state["snapshot"]["stat"][2]
    if shutil.disk_usage(work).free < size * 2:
        raise ValueError("Need at least twice the source size in free local space (samples may need more)")
    local = work / ("source" + PurePosixPath(path).suffix)
    log(f"Downloading {host}:{path} ({size / 1024**2:.1f} MiB)")
    with local.open("xb") as target:
        remote(host, "download", path, json.dumps(state["snapshot"]), stdout=target)
    if local.stat().st_size != size or recode_remote.digest(local) != state["snapshot"]["sha256"]:
        raise ValueError("Downloaded source checksum/size mismatch")
    return local, state


def recode(host, path, args):
    destination = output_path(path, args.replace)
    if not args.replace and remote_json(host, "exists", destination):
        log(f"Skipped: output already exists at {host}:{destination}")
        return
    work = workspace(args)
    try:
        local, state = download(host, path, work)
        report = benchmark(local, state["probe"], work, args)
        selected = report["selected"]
        if not selected:
            if report["errors"]:
                raise ValueError("No usable encoder; see report.json and errors above")
            log("Skipped: no tested setting met the quality target")
        else:
            output = work / ("encoded" + PurePosixPath(destination).suffix)
            log("Encoding the full file…")
            elapsed = encode(local, output, selected["encoder"], selected["quality"], video_info(state["probe"]))
            saving = 1 - output.stat().st_size / local.stat().st_size
            log(f"Full encode: {elapsed:.1f}s, saving {saving:.1%}")
            if saving < args.min_savings / 100:
                log(f"Skipped: saving is below {args.min_savings:g}%")
            else:
                validate_output(state["probe"], recode_remote.probe(output))
                log("Decoding the full output and checking its sampled quality…")
                run(FFMPEG + ["-xerror", "-err_detect", "explode", "-i", str(output),
                              "-map", "0:v", "-map", "0:a?", "-f", "null", "-"], stdout=subprocess.DEVNULL)
                scores = []
                for index, (start, seconds) in enumerate(report["windows"]):
                    sample = work / f"final-{index}.mkv"
                    extract(output, sample, start, seconds)
                    scores.append(vmaf(work / f"reference-{index}.mkv", sample, work))
                report["full_encode"] = {"bytes": output.stat().st_size, "seconds": elapsed,
                                         "savings": saving, "vmaf": scores}
                (work / "report.json").write_text(json.dumps(report, indent=2) + "\n")
                if min(scores) < args.min_vmaf:
                    raise ValueError("Full output failed sampled quality; original left untouched")
                checksum = recode_remote.digest(output)
                stage = str(PurePosixPath(path).with_name(f".recode-ssh-{uuid.uuid4().hex}.partial"))
                log(f"Uploading verified output to {host}:{destination}")
                log(f"Remote staging file (retained if interrupted): {host}:{stage}")
                with output.open("rb") as source:
                    remote(host, "upload", stage, output.stat().st_size, checksum, stdin=source)
                mode = "replace" if args.replace else "delete" if args.delete_original else "keep"
                remote_json(host, "publish", path, stage, destination, json.dumps(state["snapshot"]), checksum, mode)
                log(f"Published {host}:{destination} (original {'kept' if mode == 'keep' else 'removed'})")
        if not args.keep_work:
            shutil.rmtree(work)
    except BaseException:
        log(f"Local files retained at {work}")
        raise


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return number


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    for name in ("probe", "benchmark", "recode"):
        command = commands.add_parser(name)
        command.add_argument("target", help="HOST:/absolute/path" + (" or a local file" if name == "benchmark" else ""))
        if name != "benchmark":
            command.add_argument("-r", "--recursive", action="store_true", help="recurse into remote directories")
        if name == "probe":
            continue
        command.add_argument("--encoder", choices=("x265", "videotoolbox", "compare"), default="x265",
                             help="x265 (default, smallest); videotoolbox (fast, larger); compare tries both")
        command.add_argument("--min-vmaf", type=positive, default=95, help="required mean score in every sample (default: 95)")
        command.add_argument("--sample-seconds", type=positive, default=6, help="seconds per sample (default: 6)")
        command.add_argument("--max-slowdown", type=positive, default=5, help="with --encoder compare: software/hardware encode time limit (default: 5)")
        command.add_argument("--work-dir", type=Path, help="parent for local scratch directories")
        if name == "recode":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--replace", action="store_true", help="atomically replace the original (MKV/MP4/MOV only)")
            mode.add_argument("--delete-original", action="store_true", help="delete the original after publishing the new name")
            command.add_argument("--min-savings", type=positive, default=5, help="minimum percent saving to upload (default: 5)")
            command.add_argument("--keep-work", action="store_true", help="retain local files even on success")
    return cli


def main():
    cli = parser()
    args = cli.parse_args()
    if hasattr(os, "nice"):
        os.nice(19)  # long-running background tool; ffmpeg children (x265, VMAF) inherit the lowest CPU priority
    if getattr(args, "min_vmaf", 95) > 100 or getattr(args, "min_savings", 5) >= 100:
        cli.error("--min-vmaf must be <=100 and --min-savings must be <100")
    try:
        for tool in (("ffmpeg", "ffprobe", "ssh") if args.command != "probe" else ("ssh",)):
            if not shutil.which(tool):
                raise ValueError("Required tool not found: " + tool)
        if args.command == "benchmark":
            work = workspace(args)
            try:
                if Path(args.target).is_file():
                    source = Path(args.target).resolve()
                    info = recode_remote.probe(source)
                else:
                    host, path = remote_target(args.target)
                    source, state = download(host, path, work)
                    info = state["probe"]
                report = benchmark(source, info, work, args)
                print(json.dumps(report, indent=2))
                return 0 if report["selected"] else 1
            finally:
                log(f"Benchmark files and report retained at {work}")
        host, path = remote_target(args.target)
        files = remote_json(host, "list", path, *( ["recursive"] if args.recursive else []))
        if not files:
            raise ValueError("No video files found")
        if args.command == "probe":
            print(json.dumps({p: remote_json(host, "probe", p) for p in files}, indent=2))
            return 0
        failures = 0
        for path in files:
            log(f"Processing {host}:{path}")
            try:
                recode(host, path, args)
            except (ValueError, OSError, KeyError) as exc:
                log(f"Failed {path}: {exc}")
                failures += 1
        return 1 if failures else 0
    except (ValueError, OSError, KeyError) as exc:
        log(f"Error: {exc}")
        return 1
    except KeyboardInterrupt:
        log("Interrupted. Check the remote destination before retrying if publication had started.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
