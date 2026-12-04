import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import app
import udemy_cli as cli


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = app.App()
        self.app.output = Path(temp.name)
        self.app.course = {"id": "1", "title": "Example course"}
        self.app.user, self.app.user_id, self.app.ck = "Test user", "42", "test"

    def make_row(self, title="Example lecture", resources=(), captions=(), key="1"):
        return {"id": key, "title": title, "label": f"01.{int(key):02d}", "kind": "video",
                "section": "Section", "resources": list(resources), "caption_languages": captions, "status": ""}

    def set_rows(self, *rows):
        self.app.rows = list(rows)
        self.app.by_id = {row["id"]: row for row in rows}

    def wait_for(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Queue did not reach the expected state")

    def test_backend_lock_contention_reports_existing_queue_without_traceback(self):
        queue_path = self.app.output / "shared-queue.json"
        env = dict(os.environ, UDEMY_APP_QUEUE=str(queue_path))
        with app.queue_lock(queue_path):
            duplicate = subprocess.run([sys.executable, "-B", app.__file__], env=env,
                                       capture_output=True, text=True, timeout=10)
        self.assertEqual(duplicate.returncode, app.BACKEND_IN_USE)
        self.assertIn("already open in another backend", duplicate.stderr)
        self.assertNotIn("Traceback", duplicate.stderr)

    def test_desktop_curriculum_uses_small_pages_and_follows_next(self):
        next_page = "/courses/41/subscriber-curriculum-items/?page=2"
        pages = [
            {"results": [{"id": 1}], "next": cli.API + next_page},
            {"results": [{"id": 2}], "next": None},
        ]
        with patch.object(cli, "api_get", side_effect=pages) as get:
            self.assertEqual(cli.fetch_curriculum("41", "", compact=True), [{"id": 1}, {"id": 2}])
        first = parse_qs(urlsplit(get.call_args_list[0].args[0]).query)
        self.assertEqual(first["page_size"], ["100"])
        self.assertIn("captions", first["fields[asset]"][0])
        self.assertNotIn("media_sources", first["fields[asset]"][0])
        self.assertEqual(get.call_args_list[1].args[0], next_page)

    def test_resume_skips_unavailable_and_detects_missing_resources_with_long_titles(self):
        row = self.make_row("A" * 90, [
            {"id": "1", "filename": "first.pdf"},
            {"id": "2", "filename": "second.pdf"},
        ])
        folder, stem = self.app.artifact_location(row)
        resources = folder / f"{stem}.files"
        resources.mkdir(parents=True)
        (folder / f"{stem}.mp4").write_bytes(b"v" * 2048)
        (resources / "first.pdf").write_bytes(b"first")
        self.assertTrue(self.app.pending_artifacts(row, {}))
        (resources / "second.pdf").write_bytes(b"second")
        self.assertFalse(self.app.pending_artifacts(row, {}))
        row["caption_languages"] = ["en"]
        (folder / f"{stem}.en.vtt").write_bytes(b"vtt")
        self.assertTrue(self.app.pending_artifacts(row, {}))
        (folder / f"{stem}.en.srt").write_bytes(b"srt")
        self.assertFalse(self.app.pending_artifacts(row, {}))

    def test_existing_video_does_not_skip_missing_extras(self):
        row = self.make_row()
        folder, stem = self.app.artifact_location(row)
        folder.mkdir(parents=True)
        video = folder / f"{stem}.mp4"
        video.write_bytes(b"v" * 2048)
        job = {"id": "1", "course_id": "1", "section": row["section"], "index": 1,
               "title": row["title"], "raw": {}}
        lecture = {"asset": {"asset_type": "Video"}, "supplementary_assets": []}
        with patch.object(cli, "api_get", return_value=lecture), \
                patch.object(cli, "save_extras", return_value=["example.srt"]) as extras, \
                patch.object(cli, "fetch_playlist") as stream:
            result = cli.download_lecture(job, "", self.app.course_dir(), 1, True, {"video": False})
        self.assertEqual(result["status"], "extras")
        extras.assert_called_once()
        stream.assert_not_called()
        self.assertEqual(video.read_bytes(), b"v" * 2048)

    def test_stall_event_once_then_retry_and_complete(self):
        row = self.make_row()
        self.set_rows(row)
        started = threading.Event()
        unblock = threading.Event()
        self.addCleanup(unblock.set)
        events = []
        def mock_download(*args):
            events.append(args)
            if len(events) == 1:
                started.set()
                unblock.wait(5)
                raise TimeoutError("no data")
            return {"status": "ok"}
        with patch.object(cli, "download_lecture", side_effect=mock_download):
            self.assertTrue(self.app.start_download([], {"resume": True})["ok"])
            self.assertTrue(started.wait(2))
            self.assertFalse(self.app.start_download(["1"])["ok"])
            with app.LOCK:
                self.app.active["1"]["activity_at"] = time.monotonic() - app.STALL_SECONDS - 1
            self.assertTrue(self.app.activity()["stalled"])
            self.assertEqual([event["kind"] for event in self.app.activity()["events"]], ["stalled"])
            unblock.set()
            self.app.worker.join(5)
            self.assertFalse(self.app.worker.is_alive())
        self.assertEqual(len(events), 2)
        self.assertEqual([event["kind"] for event in self.app.activity()["events"]], ["stalled", "retry"])
        self.assertFalse(self.app.state()["progress"]["stalled"])
        self.assertEqual(row["status"], "ok")

    def test_runs_three_at_once_and_pause_does_not_complete_pending_items(self):
        self.set_rows(*(self.make_row(f"Lecture {i}", key=str(i)) for i in range(1, 6)))
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def download(job, _cookies, _target, _workers, _captions, options):
            calls.append(job["id"])
            if not release.wait(5):
                raise RuntimeError("test timed out")
            options["check_pause"]()
            return {"status": "ok"}

        with patch.object(cli, "download_lecture", side_effect=download):
            self.assertTrue(self.app.start_download([], {"resume": True})["ok"])
            self.wait_for(lambda: len(calls) == 3)
            self.assertEqual(self.app.state()["progress"]["queued"], 2)
            self.assertTrue(self.app.queue_action("pause", {})["ok"])
            release.set()
            self.app.worker.join(5)
            paused = self.app.state()["progress"]
            self.assertEqual((len(calls), paused["queued"], paused["done"], paused["failed"]), (3, 5, 0, 0))
            self.assertTrue(paused["paused"])
            self.assertTrue(self.app.queue_action("resume", {})["ok"])
            self.app.worker.join(5)
            result = self.app.state()["progress"]
            self.assertEqual((result["complete"], result["failed"]), (5, 0))

    def test_failure_messages_remove_sensitive_arguments(self):
        message = app.safe_log_text(
            "Processor failed with --key sample-key and https://example.test/media?token=sample-token"
        )
        self.assertIn("--key [redacted]", message)
        self.assertNotIn("sample-key", message)
        self.assertNotIn("sample-token", message)

    def test_system_exit_fails_only_one_item_and_retry_targets_it(self):
        self.set_rows(*(self.make_row(f"Lecture {i}", key=str(i)) for i in range(1, 5)))
        calls = []

        def download(job, *_args):
            calls.append(job["id"])
            if job["id"] == "2" and calls.count("2") == 1:
                raise SystemExit("media processor stopped")
            return {"status": "skipped" if job["id"] == "3" else "ok"}

        with patch.object(cli, "download_lecture", side_effect=download):
            self.assertTrue(self.app.start_download([], {"resume": True, "parallel": 1})["ok"])
            self.app.worker.join(5)
            p = self.app.state()["progress"]
            self.assertEqual((p["complete"], p["failed"], p["skipped"], p["queued"]), (2, 1, 1, 0))
            self.assertTrue(self.app.queue_action("retry", {})["ok"])
            self.app.worker.join(5)
        self.assertEqual(calls, ["1", "2", "3", "4", "2"])
        self.assertEqual(self.app.state()["progress"]["complete"], 3)

    def test_restore_restarts_only_unfinished_items_and_honors_pause(self):
        self.set_rows(self.make_row(key="1"), self.make_row(key="2"))
        self.app.queue_ids = ["1", "2"]
        self.app.queue_options = {"parallel": 3, "auto_resume": True, "auto_retry": True}
        self.app.queue_owner = (self.app.base, self.app.user_id)
        self.app.by_id["1"]["status"] = "ok"
        self.app.by_id["2"]["status"] = "working"
        self.app.queue_file = self.app.output / "queue.json"
        for saved_paused, auto_resume in [(True, True), (False, False), (False, True)]:
            with self.subTest(saved_paused=saved_paused, auto_resume=auto_resume):
                self.app.paused = saved_paused
                self.app.queue_options["auto_resume"] = auto_resume
                self.app._save_queue()
                recovered = app.App(self.app.queue_file)
                recovered.output = self.app.output
                recovered.user_id, recovered.ck = self.app.user_id, self.app.ck
                with patch.object(cli, "download_lecture", return_value={"status": "ok"}) as download:
                    recovered.restore_queue()
                    if saved_paused or not auto_resume:
                        self.assertTrue(recovered.state()["progress"]["paused"])
                        download.assert_not_called()
                        self.assertTrue(recovered.queue_action("resume", {})["ok"])
                    recovered.worker.join(5)
                self.assertEqual(download.call_args.args[0]["id"], "2")
                self.assertEqual(recovered.state()["progress"]["complete"], 2)

    def test_stop_retains_completed_items_and_does_not_start_more(self):
        self.set_rows(*(self.make_row(f"Lecture {i}", key=str(i)) for i in range(1, 4)))
        active = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def download(job, _cookies, _target, _workers, _captions, options):
            calls.append(job["id"])
            if job["id"] == "2":
                active.set()
                release.wait(5)
                options["check_pause"]()
            return {"status": "ok"}

        with patch.object(cli, "download_lecture", side_effect=download):
            self.assertTrue(self.app.start_download([], {"resume": True, "parallel": 1})["ok"])
            self.assertTrue(active.wait(5))
            self.assertTrue(self.app.queue_action("stop", {})["ok"])
            release.set()
            self.app.worker.join(5)
        self.assertEqual(calls, ["1", "2"])
        progress = self.app.state()["progress"]
        self.assertEqual((progress["complete"], progress["cancelled"]), (1, 2))
        self.assertFalse(progress["locked"])

    def test_retry_can_be_disabled_and_permanent_errors_are_not_retried(self):
        for options, error in [({"auto_retry": False}, TimeoutError()), ({}, FileNotFoundError())]:
            with self.subTest(error=type(error)):
                self.set_rows(self.make_row())
                with patch.object(cli, "download_lecture", side_effect=error) as download:
                    self.assertTrue(self.app.start_download(["1"], options)["ok"])
                    self.app.worker.join(3)
                    self.assertFalse(self.app.worker.is_alive())
                download.assert_called_once()
                self.assertEqual(self.app.state()["progress"]["failed"], 1)


if __name__ == "__main__":
    unittest.main()
