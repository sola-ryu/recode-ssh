"""Small Python helper sent over SSH; nothing is installed on the server."""

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


EXTENSIONS = {".mkv", ".mp4", ".mov", ".avi", ".m4v", ".webm", ".ts", ".mts"}


def fingerprint(path):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular file (symlinks are refused): " + str(path))
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def snapshot(path):
    before = fingerprint(path)
    checksum = digest(path)
    if fingerprint(path) != before:
        raise ValueError("Source changed while reading: " + str(path))
    return {"stat": before, "sha256": checksum}


def unchanged(path, expected):
    if snapshot(path) != expected:
        raise ValueError("Source changed; refusing to publish or delete it: " + str(path))


def probe(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters",
        "-of", "json", str(path),
    ]))


def discover(path, recursive):
    if path.is_symlink():
        raise ValueError("Symlinks are refused: " + str(path))
    if path.is_file():
        return [str(path)]
    if not path.is_dir():
        raise ValueError("No such file or directory: " + str(path))
    files = []
    for directory, dirs, names in os.walk(path):
        dirs[:] = sorted(d for d in dirs if not (Path(directory) / d).is_symlink()) if recursive else []
        for name in sorted(names):
            item = Path(directory) / name
            if item.suffix.lower() in EXTENSIONS and not item.is_symlink() and not item.stem.endswith(".hevc"):
                files.append(str(item))
    return files


def upload(path, size, checksum):
    created = False
    try:
        with open(path, "xb") as target:
            created = True
            os.chmod(path, 0o600)
            h = hashlib.sha256()
            count = 0
            for block in iter(lambda: sys.stdin.buffer.read(1024 * 1024), b""):
                count += len(block)
                if count > size:
                    raise ValueError("Upload exceeds expected size")
                target.write(block)
                h.update(block)
            target.flush()
            os.fsync(target.fileno())
        if count != size or h.hexdigest() != checksum:
            raise ValueError("Upload checksum/size mismatch")
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise


def publish(source, stage, destination, expected, checksum, mode):
    if source.parent != stage.parent or source.parent != destination.parent:
        raise ValueError("Staging and output must be in the source directory")
    if (mode == "replace") != (source == destination):
        raise ValueError("Invalid replacement destination")
    fingerprint(stage)
    if digest(stage) != checksum:
        raise ValueError("Staged output checksum mismatch")
    unchanged(source, expected)
    os.chmod(stage, stat.S_IMODE(os.stat(source).st_mode))
    if mode == "replace":
        os.replace(stage, source)
    else:
        # link() publishes atomically and refuses to overwrite an existing output.
        os.link(stage, destination)
        stage.unlink()
    directory = os.open(source.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
        if mode == "delete":
            unchanged(source, expected)
            source.unlink()
            os.fsync(directory)
    finally:
        os.close(directory)


def main():
    action, raw_path, *args = sys.argv[1:]
    path = Path(os.path.abspath(os.path.expanduser(raw_path)))
    if action == "list":
        result = discover(path, args == ["recursive"])
    elif action == "exists":
        result = os.path.lexists(path)
    elif action == "probe":
        fingerprint(path)
        result = probe(path)
    elif action == "inspect":
        state = snapshot(path)
        result = {"snapshot": state, "probe": probe(path)}
        if fingerprint(path) != state["stat"]:
            raise ValueError("Source changed during probe")
    elif action == "download":
        expected = json.loads(args[0])
        if fingerprint(path) != expected["stat"]:
            raise ValueError("Source changed before download")
        with open(path, "rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                sys.stdout.buffer.write(block)
        return
    elif action == "upload":
        upload(path, int(args[0]), args[1])
        result = {"uploaded": str(path)}
    elif action == "publish":
        stage, destination, expected, checksum, mode = args
        publish(path, Path(stage), Path(destination), json.loads(expected), checksum, mode)
        result = {"published": destination}
    else:
        raise ValueError("Unknown operation: " + action)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
