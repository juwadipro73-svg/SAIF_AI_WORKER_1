import importlib
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "worker"))
for key in ("FIREBASE_DB_URL", "FIREBASE_DB_SECRET", "USER_ID", "JOB_ID", "TASK_TYPE"):
    os.environ.setdefault(key, "test")
runner = importlib.import_module("runner")


class ProbeResult:
    returncode = 0
    stdout = json.dumps({"format": {"duration": "1", "format_name": "mov,mp4"},
                         "streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p"},
                                     {"codec_type": "audio", "codec_name": "aac"}]})


class VideoValidationTests(unittest.TestCase):
    def test_valid_video_is_also_decoded(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"video"); f.flush()
            with patch.object(runner.subprocess, "run", return_value=ProbeResult()), patch.object(runner, "run") as decode:
                runner.validate_final_video(f.name)
                self.assertIn("-xerror", decode.call_args.args[0])

    def test_empty_video_rejected_before_probe(self):
        with tempfile.NamedTemporaryFile() as f:
            with patch.object(runner.subprocess, "run") as probe:
                with self.assertRaises(ValueError):
                    runner.validate_final_video(f.name)
                probe.assert_not_called()

    def test_bad_codec_rejected(self):
        bad = ProbeResult()
        bad.stdout = json.dumps({"format": {"duration": "1", "format_name": "mp4"},
                                 "streams": [{"codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p"}]})
        with tempfile.NamedTemporaryFile() as f:
            f.write(b"video"); f.flush()
            with patch.object(runner.subprocess, "run", return_value=bad):
                with self.assertRaises(ValueError):
                    runner.validate_final_video(f.name)


class DriveCleanupTests(unittest.TestCase):
    def test_completed_output_is_not_deleted_after_uncertain_write(self):
        import drive_cleanup
        class Response:
            ok = True
            status_code = 200
            def raise_for_status(self): pass
            def json(self): return {"access_token": "secret"}
        with tempfile.TemporaryDirectory() as directory:
            journal = pathlib.Path(directory) / "staging.json"
            journal.write_text(json.dumps(["abcdefghij"]), encoding="utf-8")
            env = {"GDRIVE_CLIENT_ID": "x", "GDRIVE_CLIENT_SECRET": "x", "GDRIVE_REFRESH_TOKEN": "x",
                   "GDRIVE_FOLDER_ID": "", "USER_ID": "u", "JOB_ID": "j"}
            body = json.dumps({"status": "completed", "download_url": "https://drive.google.com/uc?id=abcdefghij"}).encode()
            with patch.dict(os.environ, env), patch.object(drive_cleanup, "JOURNAL", journal), \
                 patch.object(drive_cleanup.requests, "post", return_value=Response()), \
                 patch.object(drive_cleanup, "_request", return_value=(200, body)), \
                 patch.object(drive_cleanup.requests, "delete") as delete:
                drive_cleanup.cleanup()
                delete.assert_not_called()
                self.assertFalse(journal.exists())

    def test_sweep_paginates_and_protects_recorded_files(self):
        import drive_cleanup
        class Response:
            ok = True
            status_code = 200
            def __init__(self, data): self.data = data
            def raise_for_status(self): pass
            def json(self): return self.data
        jobs = {"user": {"job": {"status": "completed", "download_url": "https://drive.google.com/uc?id=final1234567",
                                   "payload": {"assets": [{"fileId": "source123456"}]}}}}
        pages = [Response({"files": [{"id": "final1234567", "name": "scene-final.mp4"},
                                     {"id": "temp12345678", "name": "beat-02.wav"}], "nextPageToken": "next"}),
                 Response({"files": [{"id": "source123456", "name": "clip-1.mp4"},
                                     {"id": "html12345678", "name": "upi_motion.html"},
                                     {"id": "unknown12345", "name": "personal.wav"}]})]
        env = {"GDRIVE_CLIENT_ID": "x", "GDRIVE_CLIENT_SECRET": "x", "GDRIVE_REFRESH_TOKEN": "x",
               "GDRIVE_FOLDER_ID": "folder", "USER_ID": "u", "JOB_ID": "j"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env), \
             patch.object(drive_cleanup, "JOURNAL", pathlib.Path(directory) / "journal"), \
             patch.object(drive_cleanup.requests, "post", return_value=Response({"access_token": "secret"})), \
             patch.object(drive_cleanup, "_request", return_value=(200, json.dumps(jobs).encode())), \
             patch.object(drive_cleanup.requests, "get", side_effect=pages) as get, \
             patch.object(drive_cleanup.requests, "delete", return_value=Response({})) as delete:
            drive_cleanup.cleanup()
            self.assertEqual(get.call_count, 2)
            self.assertEqual({call.args[0].rsplit("/", 1)[-1] for call in delete.call_args_list},
                             {"temp12345678", "html12345678"})
            self.assertIn("modifiedTime <", get.call_args_list[0].kwargs["params"]["q"])

    def test_sweep_fails_closed_if_firebase_is_unavailable(self):
        import drive_cleanup
        class Response:
            def raise_for_status(self): pass
            def json(self): return {"access_token": "secret"}
        env = {"GDRIVE_CLIENT_ID": "x", "GDRIVE_CLIENT_SECRET": "x", "GDRIVE_REFRESH_TOKEN": "x",
               "GDRIVE_FOLDER_ID": "folder"}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env), \
             patch.object(drive_cleanup, "JOURNAL", pathlib.Path(directory) / "journal"), \
             patch.object(drive_cleanup.requests, "post", return_value=Response()), \
             patch.object(drive_cleanup, "_request", side_effect=RuntimeError("offline")), \
             patch.object(drive_cleanup.requests, "get") as get, \
             patch.object(drive_cleanup.requests, "delete") as delete:
            drive_cleanup.cleanup()
            get.assert_not_called()
            delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
