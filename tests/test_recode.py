import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import recode_remote as remote
import recode_ssh as cli


def media():
    return {"format": {"duration": "20"}, "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
         "pix_fmt": "yuv420p", "field_order": "progressive"},
        {"codec_type": "audio", "codec_name": "aac", "channels": 2, "sample_rate": "48000"},
    ]}


class PlanningTests(unittest.TestCase):
    def test_quality_and_slowdown_selection(self):
        hardware = {"encoder": "videotoolbox", "bytes": 100, "seconds": 1, "passed": True}
        software = {"encoder": "x265", "bytes": 70, "seconds": 4, "passed": True}
        self.assertIs(cli.choose([hardware, software], 5), software)
        self.assertIs(cli.choose([{**hardware, "bytes": 200}, hardware, software], 5), software)
        self.assertIs(cli.choose([hardware, {**software, "seconds": 6}], 5), hardware)
        self.assertIs(cli.choose([{**hardware, "passed": False}, software], 5), software)
        self.assertIsNone(cli.choose([{**software, "passed": False}], 5))
        self.assertEqual(cli.choose([{**hardware, "speed_seconds": 1}, {**software, "speed_seconds": 6}], 5)["encoder"], "videotoolbox")

    def test_sample_windows_fit_short_and_long_files(self):
        self.assertEqual(cli.sample_windows(2, 6), [(0, 2)])
        windows = cli.sample_windows(100, 6)
        self.assertEqual(len(windows), 3)
        self.assertTrue(all(start >= 0 and start + length <= 100 for start, length in windows))

    def test_video_duration_ignores_subtitle_tail(self):
        info = media()
        info["streams"][0]["duration"] = "20"
        info["format"]["duration"] = "22"
        self.assertEqual(cli.duration(info), 20)

    def test_unsafe_media_rejected(self):
        for changes in ({"color_transfer": "smpte2084"}, {"pix_fmt": "yuv444p"},
                        {"closed_captions": 1},
                        {"field_order": "tt"}, {"side_data_list": [{"side_data_type": "DOVI configuration record"}]},
                        {"side_data_list": [{"rotation": 90}]}):
            info = media()
            info["streams"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                cli.video_info(info)
        info = media()
        info["streams"].append(info["streams"][0].copy())
        with self.assertRaises(ValueError):
            cli.video_info(info)

    def test_stream_loss_duration_and_depth_rejected(self):
        source = media()
        encoded = copy.deepcopy(source)
        encoded["streams"][0]["codec_name"] = "hevc"
        encoded["streams"][0]["disposition"] = {"new_ffprobe_flag": 0}
        cli.validate_output(source, encoded)
        for change in (lambda x: x["streams"].pop(),
                       lambda x: x["format"].update(duration="19"),
                       lambda x: x["streams"][0].update(pix_fmt="yuv420p10le"),
                       lambda x: x["streams"][1].update(codec_name="mp3")):
            output = copy.deepcopy(encoded)
            change(output)
            with self.assertRaises(ValueError):
                cli.validate_output(source, output)

    def test_quality_search_refines_both_scales(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            args = cli.parser().parse_args(["benchmark", "unused", "--encoder", "compare"])

            def encode(source, output, encoder, quality, video):
                output.write_bytes(b"x" * (quality if encoder == "videotoolbox" else 40 - quality))
                return 1

            def score(reference, encoded, work):
                encoder, quality, _ = encoded.stem.split("-")
                passed = int(quality) >= 57 if encoder == "videotoolbox" else int(quality) <= 23
                return 96 if passed else 94

            with patch.object(cli, "extract"), patch.object(cli, "encode", side_effect=encode), \
                    patch.object(cli, "vmaf", side_effect=score), patch.object(cli, "log"), \
                    patch.object(cli, "run"), patch.object(cli.time, "monotonic", side_effect=(0, 1, 2, 3)):
                report = cli.benchmark(work / "unused", media(), work, args)
            passing = [r for r in report["results"] if r["passed"]]
            self.assertEqual(min(r["quality"] for r in passing if r["encoder"] == "videotoolbox"), 57)
            self.assertEqual(max(r["quality"] for r in passing if r["encoder"] == "x265"), 23)
            self.assertEqual(report["selected"]["quality"], 23)

    def test_remote_targets_and_output_names(self):
        self.assertEqual(cli.remote_target("me@nas:/videos/a ' $() movie.mkv"),
                         ("me@nas", "/videos/a ' $() movie.mkv"))
        for invalid in ("-oProxyCommand=bad:/movie", "host:relative", "host with space:/movie"):
            with self.assertRaises(ValueError):
                cli.remote_target(invalid)
        self.assertEqual(cli.output_path("/a.mp4", False), "/a.hevc.mp4")
        self.assertEqual(cli.output_path("/a.avi", False), "/a.hevc.mkv")
        with self.assertRaises(ValueError):
            cli.output_path("/a.avi", True)

    def test_cli_rejects_nonfinite_numbers(self):
        for number in ("nan", "inf", "0", "-1"):
            with self.assertRaises(Exception):
                cli.positive(number)


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "original.mkv"
        self.stage = self.root / ".stage.partial"
        self.destination = self.root / "original.hevc.mkv"
        self.source.write_bytes(b"original video bytes")
        self.stage.write_bytes(b"smaller")
        self.state = remote.snapshot(self.source)
        self.checksum = remote.digest(self.stage)

    def publish(self, mode="keep"):
        remote.publish(self.source, self.stage, self.source if mode == "replace" else self.destination,
                       self.state, self.checksum, mode)

    def test_keep_replace_and_delete(self):
        self.publish()
        self.assertTrue(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), b"smaller")
        self.assertFalse(self.stage.exists())
        self.destination.unlink()
        self.stage.write_bytes(b"smaller")
        self.publish("replace")
        self.assertEqual(self.source.read_bytes(), b"smaller")
        self.state = remote.snapshot(self.source)
        self.stage.write_bytes(b"smaller")
        self.publish("delete")
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), b"smaller")

    def test_corrupt_staging_never_changes_source(self):
        self.stage.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.publish("replace")
        self.assertEqual(remote.snapshot(self.source), self.state)

    def test_changed_source_never_published_or_deleted(self):
        self.source.write_bytes(b"changed by someone else")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.publish("delete")
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())

    def test_existing_destination_never_overwritten(self):
        self.destination.write_bytes(b"already here")
        with self.assertRaises(FileExistsError):
            self.publish("delete")
        self.assertEqual(self.destination.read_bytes(), b"already here")
        self.assertEqual(remote.snapshot(self.source), self.state)

    def test_symlink_source_and_staging_refused(self):
        link = self.root / "link.mkv"
        link.symlink_to(self.source)
        with self.assertRaises(ValueError):
            remote.snapshot(link)
        self.stage.unlink()
        self.stage.symlink_to(self.source)
        with self.assertRaises(ValueError):
            self.publish("replace")

    def test_upload_checksum_failure_removes_only_new_stage(self):
        self.stage.unlink()
        with patch.object(sys, "stdin", type("Input", (), {"buffer": io.BytesIO(b"wrong")})()):
            with self.assertRaises(ValueError):
                remote.upload(self.stage, 5, hashlib.sha256(b"right").hexdigest())
        self.assertFalse(self.stage.exists())
        self.stage.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            remote.upload(self.stage, 0, "")
        self.assertEqual(self.stage.read_bytes(), b"existing")

    def test_recursive_discovery_skips_outputs_and_symlinks(self):
        child = self.root / "child"
        child.mkdir()
        (child / "episode.mp4").touch()
        self.destination.touch()
        (self.root / "linked.mkv").symlink_to(self.source)
        self.assertEqual(remote.discover(self.root, False), [str(self.source)])
        self.assertEqual(remote.discover(self.root, True), [str(self.source), str(child / "episode.mp4")])

    def test_ssh_shell_quoting_with_hostile_filename(self):
        hostile = self.root / "spaces ' ; $(touch INJECTED) `touch INJECTED`\nvideo.mkv"
        hostile.write_bytes(b"safe")

        def local_ssh(command, **kwargs):
            return original_run(["/bin/sh", "-c", command[-1]], **kwargs)

        original_run = cli.run
        with patch.object(cli, "run", side_effect=local_ssh):
            result = cli.remote_json("fake", "list", hostile)
        self.assertEqual(result, [str(hostile)])
        self.assertFalse(Path("INJECTED").exists())


@unittest.skipUnless(os.environ.get("RECODE_INTEGRATION") == "1", "set RECODE_INTEGRATION=1 for real encoder tests")
class EncoderIntegrationTests(unittest.TestCase):
    def test_quality_comparison_tolerates_timestamp_rounding(self):
        with tempfile.TemporaryDirectory(prefix="recode-metric-") as directory:
            root = Path(directory)
            reference, rounded = root / "reference.mkv", root / "rounded.mkv"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=320x180:rate=24000/1001:duration=2", "-c:v", "ffv1", str(reference)], check=True)
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(reference), "-vf", "setpts=PTS-if(mod(N\\,3)\\,1\\,0)",
                            "-c:v", "ffv1", "-enc_time_base", "demux", str(rounded)], check=True)
            self.assertGreater(cli.vmaf(reference, rounded, root), 99.9)

    def test_fractional_frame_timestamps_survive_both_encoders(self):
        with tempfile.TemporaryDirectory(prefix="recode-timestamps-") as directory:
            root = Path(directory)
            source = root / "offset.mkv"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=320x180:rate=24000/1001:duration=3",
                            "-f", "lavfi", "-i", "sine=sample_rate=48000:duration=3", "-c:v", "libx264",
                            "-crf", "10", "-c:a", "aac", str(source)], check=True)
            info = remote.probe(source)
            video = cli.video_info(info)
            for encoder in ("videotoolbox", "x265"):
                output = root / (encoder + ".mkv")
                cli.encode(source, output, encoder, 75 if encoder == "videotoolbox" else 20, video)
                encoded = remote.probe(output)["streams"][0]
                self.assertAlmostEqual(float(encoded["start_time"]), float(video["start_time"]), delta=0.001)
                self.assertEqual(cli.frame_count(source), cli.frame_count(output))

    def test_real_hardware_and_software_then_verified_publication(self):
        with tempfile.TemporaryDirectory(prefix="recode-integration-") as directory:
            root = Path(directory)
            source = root / "source ' $literal.mkv"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=4",
                            "-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264", "-crf", "10",
                            "-c:a", "aac", "-metadata:s:a:0", "language=eng", str(source)], check=True)
            original = remote.digest(source)
            args = cli.parser().parse_args(["recode", "fake:" + str(source), "--sample-seconds", "0.5",
                                            "--work-dir", str(root), "--keep-work", "--encoder", "compare", "--max-slowdown", "100"])
            original_run = cli.run

            def local_ssh(command, **kwargs):
                return original_run(["/bin/sh", "-c", command[-1]] if command[0] == "ssh" else command, **kwargs)

            with patch.object(cli, "run", side_effect=local_ssh):
                cli.recode("fake", str(source), args)
            output = source.with_name(source.stem + ".hevc.mkv")
            self.assertEqual(remote.digest(source), original)
            self.assertTrue(output.exists())
            self.assertLess(output.stat().st_size, source.stat().st_size)
            report_path = next(root.glob("recode-ssh-*/report.json"))
            report = json.loads(report_path.read_text())
            self.assertEqual({r["encoder"] for r in report["results"]}, {"videotoolbox", "x265"})
            self.assertTrue(all(score >= 95 for score in report["full_encode"]["vmaf"]))

    def test_hardware_ten_bit_mp4_replacement(self):
        with tempfile.TemporaryDirectory(prefix="recode-ten-bit-") as directory:
            root = Path(directory)
            source = root / "ten-bit.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=4",
                            "-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264", "-crf", "10",
                            "-pix_fmt", "yuv420p10le", "-color_primaries", "bt709", "-color_trc", "bt709",
                            "-colorspace", "bt709", "-color_range", "tv", "-c:a", "aac", str(source)], check=True)
            args = cli.parser().parse_args(["recode", "fake:" + str(source), "--sample-seconds", "0.5",
                                            "--work-dir", str(root), "--encoder", "videotoolbox", "--replace"])
            original_run = cli.run

            def local_ssh(command, **kwargs):
                return original_run(["/bin/sh", "-c", command[-1]] if command[0] == "ssh" else command, **kwargs)

            with patch.object(cli, "run", side_effect=local_ssh):
                cli.recode("fake", str(source), args)
            info = remote.probe(source)
            self.assertEqual(info["streams"][0]["codec_name"], "hevc")
            self.assertEqual(info["streams"][0]["pix_fmt"], "yuv420p10le")
            self.assertEqual(info["streams"][0]["codec_tag_string"], "hvc1")


if __name__ == "__main__":
    unittest.main()
