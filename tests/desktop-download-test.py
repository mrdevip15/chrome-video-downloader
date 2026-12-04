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

    def make_row(self, title="Example lecture", resources=(), captions=()):
        return {"id": "1", "title": title, "label": "01.01", "kind": "video",
                "section": "Section", "resources": list(resources), "caption_languages": captions, "status": ""}

    def set_rows(self, row):
        self.app.rows = [row]
        self.app.by_id = {row["id"]: row}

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
                self.app.activity_at = time.monotonic() - app.STALL_SECONDS - 1
            self.assertTrue(self.app.activity()["stalled"])
            self.assertEqual([event["kind"] for event in self.app.activity()["events"]], ["stalled"])
            unblock.set()
            self.app.worker.join(5)
            self.assertFalse(self.app.worker.is_alive())
        self.assertEqual(len(events), 2)
        self.assertEqual([event["kind"] for event in self.app.activity()["events"]], ["stalled", "retry"])
        self.assertFalse(self.app.state()["progress"]["stalled"])
        self.assertEqual(row["status"], "ok")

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
