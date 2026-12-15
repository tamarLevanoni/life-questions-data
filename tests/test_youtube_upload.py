"""Offline tests. No real database, OAuth or YouTube requests are permitted."""
import argparse
import csv
import io
import json
import os
import socket
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from youtube_upload import api
from youtube_upload.__main__ import parser, run, upload_rows
from youtube_upload.core import (Candidate, INTRO, ToolError, fingerprint, metadata,
                                 metadata_hash, plan, write_preview)
from youtube_upload.state import State
from youtube_upload.sync import apply_links, link_plan, sync_links, verify_remote

SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=SECRET"
BOOK = "שאלות מהחיים 5"


def story(order=1, **changes):
    value = dict(id=f"story-{order}", storyOrder=order, title="אסור להזיק על מנת לשלם",
                 storyBody="  סיפור מקורי\nעם שורה נוספת.  ", conceptsFromIndex=["נזיקין"],
                 keywordsFromIndex=["תשלום"], keywordsAi=["תשלום", "ממון"], topicName="דיני נזיקין",
                 videoUrl=None, shortAnswer="ANSWER MUST NOT LEAK", expansion="EXPANSION MUST NOT LEAK")
    value.update(changes)
    return value


def response(status=200, data=None, headers=None):
    r = Mock(status_code=status, headers=headers or {})
    r.json.return_value = data if data is not None else {}
    return r


class OfflineTest(unittest.TestCase):
    def setUp(self):
        self.no_network = patch.object(socket.socket, "connect", side_effect=AssertionError("Network forbidden"))
        self.no_network.start()
        self.addCleanup(self.no_network.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.videos = self.root / "videos"
        self.videos.mkdir()
        self.state = State(self.root / "private")

    def video(self, name="1.mp4", content=b"abcdefgh"):
        path = self.videos / name
        path.write_bytes(content)
        return path

    def candidate(self, order=1):
        path = self.video(f"{order}.mp4", bytes([order]) * 8)
        item = story(order)
        body, _ = metadata(item)
        return Candidate(path, order, item, body)

    def entry(self, row, **changes):
        value = dict(story_id=row.story_id, story_order=row.order, book_name=BOOK,
                     fingerprint=fingerprint(row.path), metadata_hash=metadata_hash(row.body),
                     file_path=str(row.path), status="prepared")
        value.update(changes)
        self.state.data["entries"][row.story_id] = value
        return value

    def client(self, responses):
        session = Mock()
        session.request.side_effect = responses
        return api.YouTube(session)

    def test_exact_metadata_without_answers_or_rewriting(self):
        s = story()
        body, errors = metadata(s)
        self.assertFalse(errors)
        self.assertEqual(body["snippet"]["title"], s["title"] + " | שאלות מהחיים")
        self.assertEqual(body["snippet"]["description"], INTRO + "\n\n" + s["storyBody"] +
                         "\n\nרוצה לקרוא את התשובה המלאה? כנס עכשיו!\nhttps://stories.th-lod.org/story/story-1")
        self.assertNotIn("MUST NOT LEAK", body["snippet"]["description"])
        self.assertEqual(body["status"], {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                                          "containsSyntheticMedia": True})
        self.assertEqual(body["snippet"]["tags"].count("תשלום"), 1)

    def test_limits_do_not_truncate(self):
        s = story(title="א" * 100, storyBody="א" * 4900)
        body, errors = metadata(s)
        self.assertIn(s["storyBody"], body["snippet"]["description"])
        self.assertGreaterEqual(len(errors), 3)

    def test_utf8_byte_limit_even_below_5000_characters(self):
        body, errors = metadata(story(storyBody="א" * 2600))
        self.assertLess(len(body["snippet"]["description"]), 5000)
        self.assertTrue(any("בתים" in e for e in errors))

    def test_invalid_metadata_is_flagged(self):
        for change in [dict(title=""), dict(storyBody=" "), dict(title="שם — ארוך"),
                       dict(title="שם 😀"), dict(storyBody="<html>"),
                       dict(keywordsAi=["x" * 501])]:
            with self.subTest(change=change):
                self.assertTrue(metadata(story(**change))[1])

    def test_mapping_uses_story_order_not_record_position(self):
        self.video("42.mp4")
        rows = plan(self.videos, [story(119), story(42), story(1)], {})
        self.assertEqual(rows[0].story_id, "story-42")
        self.assertEqual(rows[0].status, "ready")

    def test_duplicates_leading_zero_extensions_missing_and_invalid_numbers(self):
        for name in ["1.mp4", "01.mov", "bad.mp4", "0.mp4", "8.mp4"]:
            self.video(name)
        rows = plan(self.videos, [story(1)], {})
        self.assertTrue(all(row.status == "invalid" for row in rows))
        self.assertEqual(sum(any("כפול" in e for e in row.errors) for row in rows), 2)

    def test_duplicate_database_orders_fail(self):
        self.video()
        self.assertEqual(plan(self.videos, [story(), story(id="other")], {})[0].status, "invalid")

    def test_empty_file_and_symlink_are_rejected(self):
        target = self.video(content=b"")
        (self.videos / "2.mp4").symlink_to(target)
        self.assertTrue(all(r.status == "invalid" for r in plan(self.videos, [story(), story(2)], {})))

    def test_cloud_only_replacements_are_skipped_without_reading_content(self):
        row = self.candidate()
        self.entry(row, status="uploaded", video_id="old", playlist_added=True)
        with patch("youtube_upload.core.is_cloud_only", return_value=True), \
                patch.object(Path, "open", side_effect=AssertionError("Must not download")):
            rows = plan(self.videos, [row.story], self.state.data, replace_changed=True)
            self.assertEqual(rows[0].status, "cloud_only")
            with self.assertRaises(ToolError):
                fingerprint(row.path)

    def test_cloud_only_duplicate_does_not_block_local_video(self):
        self.video("1.mp4")
        self.video("01.mov")
        with patch("youtube_upload.core.is_cloud_only", side_effect=lambda path: path.name == "01.mov"):
            rows = {row.path.name: row for row in plan(self.videos, [story()], {})}
        self.assertEqual(rows["1.mp4"].status, "ready")
        self.assertEqual(rows["01.mov"].status, "cloud_only")

    def test_cloud_file_is_not_uploaded_if_evicted_after_planning(self):
        row = self.candidate()
        entry = self.entry(row, session_url=SESSION, status="uploading")
        for checks in ([True], [False, True]):
            client = self.client([])
            with patch.object(api, "is_cloud_only", side_effect=checks), \
                    patch.object(Path, "open", side_effect=AssertionError("Must not download")), \
                    self.assertRaises(ToolError):
                client.upload(row, entry, self.state)
            client.session.request.assert_not_called()

    def test_existing_video_url_skipped(self):
        self.video()
        self.assertEqual(plan(self.videos, [story(videoUrl="https://youtu.be/existing")], {})[0].status,
                         "already_uploaded")

    def test_explicit_exception_allows_only_the_authorized_existing_story(self):
        self.video()
        self.video("2.mp4")
        stories = [story(videoUrl="https://youtu.be/old1"), story(2, videoUrl="https://youtu.be/old2")]
        rows = plan(self.videos, stories, {}, {1})
        self.assertEqual(rows[0].status, "ready")
        self.assertEqual(rows[1].status, "already_uploaded")

    def test_existing_url_exception_never_reuploads_a_locally_completed_video(self):
        row = self.candidate()
        row.story["videoUrl"] = "https://youtu.be/old"
        self.entry(row, video_id="new", playlist_added=True)
        self.assertEqual(plan(self.videos, [row.story], self.state.data, {1})[0].status, "already_uploaded")

    def test_state_skips_completed_and_marks_playlist_repair(self):
        row = self.candidate()
        entry = self.entry(row, video_id="v1", playlist_added=True)
        self.assertEqual(plan(self.videos, [row.story], self.state.data)[0].status, "already_uploaded")
        entry["playlist_added"] = False
        self.assertEqual(plan(self.videos, [row.story], self.state.data)[0].status, "playlist_pending")

    def test_unknown_initiation_is_blocked(self):
        row = self.candidate()
        self.entry(row, status="initiating")
        self.assertEqual(plan(self.videos, [row.story], self.state.data)[0].status, "invalid")

    def test_csv_preserves_full_multiline_description(self):
        row = self.candidate()
        output = self.root / "preview.csv"
        write_preview([row], output)
        with output.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows[0]), 8)
        self.assertEqual(rows[1][4], row.body["snippet"]["description"])

    def test_corrupted_state_never_resets(self):
        with self.state.locked():
            self.state.save()
        self.state.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ToolError):
            self.state.load()

    def test_atomic_state_permissions_and_lock_exclusion(self):
        with self.state.locked():
            self.state.save()
            with self.assertRaises(ToolError):
                with State(self.state.directory).locked():
                    pass
        self.assertEqual(self.state.path.stat().st_mode & 0o777, 0o600)

    def test_default_upload_and_preview_never_connect_to_youtube(self):
        self.video()
        for command in ["preview", "upload"]:
            args = parser().parse_args([command, "--videos-dir", str(self.videos), "--output", str(self.root / "p.csv")])
            with patch("youtube_upload.__main__.State", return_value=self.state), \
                    patch("youtube_upload.__main__.fetch_stories", return_value=[story()]), \
                    patch("youtube_upload.api.YouTube.connect", side_effect=AssertionError("No OAuth")), \
                    patch.dict(os.environ, {"DRY_RUN": "true"}), redirect_stdout(io.StringIO()):
                self.assertEqual(run(args), 0)

    def test_execute_requires_both_confirmations_before_database_access(self):
        for flags in [[], ["--confirm-upload"], ["--confirm-not-made-for-kids"]]:
            args = parser().parse_args(["upload", "--execute"] + flags)
            with patch("youtube_upload.__main__.State", return_value=self.state), \
                    patch("youtube_upload.__main__.fetch_stories", side_effect=AssertionError("No DB")):
                with self.assertRaises(ToolError):
                    run(args)

    def test_explicit_dry_run_overrides_environment(self):
        self.video()
        args = parser().parse_args(["upload", "--dry-run", "--videos-dir", str(self.videos),
                                   "--output", str(self.root / "p.csv")])
        with patch("youtube_upload.__main__.State", return_value=self.state), \
                patch("youtube_upload.__main__.fetch_stories", return_value=[story()]), \
                patch("youtube_upload.api.YouTube.connect", side_effect=AssertionError("No OAuth")), \
                patch.dict(os.environ, {"DRY_RUN": "false"}), redirect_stdout(io.StringIO()):
            self.assertEqual(run(args), 0)

    def test_resume_after_interruption_queries_server_and_does_not_restart(self):
        row = self.candidate()
        entry = self.entry(row)
        client = self.client([response(headers={"Location": SESSION}), response(308),
                              response(308, headers={"Range": "bytes=0-3"}), KeyboardInterrupt()])
        with patch.object(api, "CHUNK", 4), self.assertRaises(KeyboardInterrupt):
            client.upload(row, entry, self.state)
        restored = State(self.state.directory)
        restored.load()
        entry = restored.data["entries"][row.story_id]
        resumed = self.client([response(308, headers={"Range": "bytes=0-3"}), response(201, {"id": "video-1"})])
        with patch.object(api, "CHUNK", 4):
            resumed.upload(row, entry, restored)
        self.assertTrue(all(c.args[0] == "PUT" for c in resumed.session.request.call_args_list))
        self.assertEqual(resumed.session.request.call_args_list[1].kwargs["headers"]["Content-Range"], "bytes 4-7/8")
        self.assertEqual(entry["video_id"], "video-1")
        self.assertEqual(entry["status"], "playlist_pending")

    def test_lost_final_response_recovers_id_without_reupload(self):
        row = self.candidate()
        entry = self.entry(row, session_url=SESSION, status="uploading")
        client = api.YouTube(Mock())
        client.request = Mock(side_effect=[response(308), api.Retryable(), response(201, {"id": "recovered"})])
        with patch.object(api, "pause"):
            client.upload(row, entry, self.state)
        self.assertEqual(entry["video_id"], "recovered")
        self.assertEqual(entry["bytes_uploaded"], entry["fingerprint"]["size"])
        self.assertEqual(client.request.call_args_list[-1].kwargs["data"], b"")

    def test_expired_session_does_not_automatically_start_another_upload(self):
        row = self.candidate()
        entry = self.entry(row, session_url=SESSION, status="uploading")
        client = self.client([response(404)])
        with self.assertRaises(ToolError):
            client.upload(row, entry, self.state)
        self.assertEqual(entry["status"], "needs_review")
        self.assertEqual(client.session.request.call_count, 1)

    def test_quota_is_never_retried_and_definite_rejection_can_resume_later(self):
        row = self.candidate()
        entry = self.entry(row)
        client = self.client([response(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}})])
        with self.assertRaises(api.QuotaError):
            client.upload(row, entry, self.state)
        self.assertEqual(client.session.request.call_count, 1)
        self.assertEqual(entry["status"], "prepared")

    def test_post_with_uncertain_result_is_never_retried(self):
        client = self.client([response(503)])
        with self.assertRaises(api.Retryable):
            client.request("POST", "playlists", json={})
        self.assertEqual(client.session.request.call_count, 1)

    def test_get_retries_transient_failure(self):
        client = self.client([response(503), response(data={"items": []})])
        with patch.object(api, "pause"):
            self.assertEqual(client.get("playlists"), {"items": []})
        self.assertEqual(client.session.request.call_count, 2)

    def test_existing_playlist_found_on_later_page_is_reused(self):
        client = self.client([response(data={"items": [], "nextPageToken": "page2"}),
                              response(data={"items": [{"id": "p1", "snippet": {"title": BOOK}}]})])
        self.assertEqual(client.playlist(BOOK, self.state, BOOK), "p1")
        self.assertTrue(all(c.args[0] == "GET" for c in client.session.request.call_args_list))

    def test_playlist_must_match_full_database_book_name(self):
        client = self.client([])
        with self.assertRaises(ToolError):
            client.playlist("שאלות מהחיים 5", self.state, "שאלות מהחיים 5 - דיני נזיקין")
        client.session.request.assert_not_called()

    def test_upload_uses_full_book_name_for_playlist_without_override(self):
        book = "שאלות מהחיים 1 - הלכות אבידה ומציאה, פקדון ושכירות"
        args = argparse.Namespace(book=book, limit=1, confirm_pilot_reviewed=False)
        client = Mock()
        client.category.return_value = "27"
        client.playlist.side_effect = ToolError("stop before upload")
        with self.assertRaises(ToolError):
            upload_rows([self.candidate()], args, self.state, client)
        client.playlist.assert_called_once_with(book, self.state, book)

    def test_short_playlist_override_rejected_before_database_access(self):
        args = parser().parse_args(["preview", "--book", "שאלות מהחיים 5 - דיני נזיקין",
                                   "--playlist", "שאלות מהחיים 5", "--videos-dir", str(self.videos)])
        with patch("youtube_upload.__main__.State", return_value=self.state), \
                patch("youtube_upload.__main__.fetch_stories") as fetch:
            with self.assertRaises(ToolError):
                run(args)
        fetch.assert_not_called()

    def test_story_selection_limits_preview_to_requested_files(self):
        self.video("2.mp4")
        self.video("3.mp4")
        output = self.root / "selected.csv"
        args = parser().parse_args(["preview", "--videos-dir", str(self.videos), "--story", "3", "--output", str(output)])
        with patch("youtube_upload.__main__.State", return_value=self.state), \
                patch("youtube_upload.__main__.fetch_stories", return_value=[story(2), story(3)]), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(run(args), 0)
        with output.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.reader(stream))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][1], "3.mp4")

    def test_uncertain_playlist_creation_does_not_create_duplicate(self):
        self.state.data["playlists"][BOOK] = {"status": "creating"}
        client = self.client([response(data={"items": []})])
        with self.assertRaises(ToolError):
            client.playlist(BOOK, self.state, BOOK)
        self.assertEqual(client.session.request.call_count, 1)

    def test_playlist_creation_is_private(self):
        client = self.client([response(data={"items": []}), response(201, {"id": "p1"})])
        client.playlist(BOOK, self.state, BOOK)
        self.assertEqual(client.session.request.call_args.kwargs["json"]["status"]["privacyStatus"], "private")

    def test_existing_playlist_membership_is_reused_after_crash(self):
        row = self.candidate()
        entry = self.entry(row, video_id="v1", playlist_insert_attempted=True)
        client = self.client([response(data={"items": [{"id": "pi1"}]})])
        client.add_to_playlist("p1", entry, self.state)
        self.assertEqual(entry["status"], "uploaded")
        self.assertEqual(client.session.request.call_count, 1)

    def test_remote_session_from_untrusted_host_is_blocked(self):
        with self.assertRaises(ToolError):
            api.valid_session("https://attacker.example/upload/youtube/v3/videos")

    def test_channel_mismatch_blocks_upload(self):
        client = self.client([response(data={"items": [{"id": "other"}]})])
        with self.assertRaises(ToolError):
            client.check_channel("expected")

    def test_pilot_cannot_exceed_two_across_runs_and_bulk_requires_review(self):
        rows = [self.candidate(i) for i in range(1, 5)]
        args = argparse.Namespace(book=BOOK, limit=10, confirm_pilot_reviewed=False)
        client = Mock()
        client.category.return_value = "27"
        def complete(row, entry, state):
            entry.update(video_id=f"v{row.order}", video_url=f"https://youtu.be/v{row.order}")
        def playlist_done(pid, entry, state):
            entry["playlist_added"] = True
        client.upload.side_effect = complete
        client.add_to_playlist.side_effect = playlist_done
        with self.state.locked(), redirect_stdout(io.StringIO()):
            upload_rows(rows, args, self.state, client)
            upload_rows(rows[2:], args, self.state, client)
            self.assertEqual(client.upload.call_count, 2)
            args.confirm_pilot_reviewed = True
            upload_rows(rows[2:], args, self.state, client)
            self.assertEqual(client.upload.call_count, 4)

    def test_bulk_flag_before_pilot_is_rejected(self):
        args = argparse.Namespace(book=BOOK, limit=10, confirm_pilot_reviewed=True)
        with self.assertRaises(ToolError):
            upload_rows([self.candidate()], args, self.state, Mock())

    def test_changed_file_blocks_resume_before_playlist_mutation(self):
        row = self.candidate()
        row.body["snippet"]["categoryId"] = "27"
        self.entry(row, session_url=SESSION, status="uploading")
        row.path.write_bytes(b"changed")
        args = argparse.Namespace(book=BOOK, limit=2, confirm_pilot_reviewed=False)
        client = Mock()
        client.category.return_value = "27"
        with self.assertRaises(ToolError):
            upload_rows([row], args, self.state, client)
        client.playlist.assert_not_called()

    def test_link_plan_keeps_previous_url_and_is_idempotent(self):
        row = self.candidate()
        entry = self.entry(row, status="uploaded", video_id="new", video_url="https://www.youtube.com/watch?v=new",
                           previous_video_url="https://youtu.be/old", playlist_added=True)
        row.story["videoUrl"] = "https://youtu.be/old"
        change = link_plan([entry], [row.story])[0]
        self.assertEqual(change["old_url"], "https://youtu.be/old")
        self.assertFalse(change["already_linked"])
        row.story["videoUrl"] = entry["video_url"]
        self.assertTrue(link_plan([entry], [row.story])[0]["already_linked"])

    def test_link_plan_blocks_concurrent_change_or_incomplete_upload(self):
        row = self.candidate()
        entry = self.entry(row, status="uploaded", video_id="new", video_url="https://www.youtube.com/watch?v=new",
                           previous_video_url=None, playlist_added=True)
        row.story["videoUrl"] = "https://youtu.be/changed-externally"
        with self.assertRaises(ToolError):
            link_plan([entry], [row.story])
        row.story["videoUrl"] = None
        entry["playlist_added"] = False
        with self.assertRaises(ToolError):
            link_plan([entry], [row.story])

    def test_db_update_checks_every_locked_row_before_any_write(self):
        conn, cur = MagicMock(), MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        cur.fetchall.return_value = [dict(id="s1", storyOrder=1, videoUrl="external")]
        changes = [dict(story_id="s1", story_order=1, old_url=None, new_url="new")]
        with patch("load_to_db.psycopg2.connect", return_value=conn), patch.dict(os.environ, {"DATABASE_URL": "mock"}):
            with self.assertRaises(ToolError):
                apply_links(BOOK, changes)
        self.assertFalse(any(c.args[0].strip().startswith("UPDATE") for c in cur.execute.call_args_list))
        self.assertIs(conn.__exit__.call_args.args[0], ToolError)

    def test_db_update_changes_only_video_url_and_skips_already_linked(self):
        conn, cur = MagicMock(), MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        cur.fetchall.return_value = [dict(id="s1", storyOrder=1, videoUrl=None), dict(id="s2", storyOrder=2, videoUrl="new2")]
        cur.rowcount = 1
        changes = [dict(story_id="s1", story_order=1, old_url=None, new_url="new1"),
                   dict(story_id="s2", story_order=2, old_url=None, new_url="new2")]
        with patch("load_to_db.psycopg2.connect", return_value=conn), patch.dict(os.environ, {"DATABASE_URL": "mock"}):
            self.assertEqual(apply_links(BOOK, changes), 1)
        updates = [c for c in cur.execute.call_args_list if c.args[0].strip().startswith("UPDATE")]
        self.assertEqual(len(updates), 1)
        self.assertIn('SET "videoUrl" = %s', updates[0].args[0])
        self.assertNotIn("updatedAt", updates[0].args[0])
        self.assertEqual(updates[0].args[1], ("new1", "s1", None))
        self.assertIsNone(conn.__exit__.call_args.args[0])

    def test_remote_verification_accepts_tag_reordering_and_hebrew_alias(self):
        row = self.candidate()
        row.body["snippet"]["categoryId"] = "27"
        entry = self.entry(row, video_id="v1", video_url="https://www.youtube.com/watch?v=v1", playlist_id="p1")
        snippet = dict(row.body["snippet"], tags=list(reversed(row.body["snippet"]["tags"])),
                       defaultLanguage="iw", defaultAudioLanguage="iw", channelId="channel")
        client = Mock()
        client.get.return_value = {"items": [{"id": "v1", "snippet": snippet,
                                             "status": dict(row.body["status"], uploadStatus="processed")}]}
        client.pages.return_value = [{"snippet": {"resourceId": {"videoId": "v1"}}}]
        with patch("youtube_upload.sync.atomic_json"), patch.dict(os.environ, {"YOUTUBE_CHANNEL_ID": "channel"}):
            self.assertTrue(verify_remote(client, [entry], [row.story]))
            snippet["description"] += "unexpected change"
            with self.assertRaises(ToolError):
                verify_remote(client, [entry], [row.story])

    def test_sync_execute_requires_explicit_database_confirmation(self):
        args = parser().parse_args(["sync-links", "--execute"])
        with patch("youtube_upload.__main__.State", return_value=self.state), \
                patch("youtube_upload.sync.sync_links", side_effect=AssertionError("Must not reach DB")):
            with self.assertRaises(ToolError):
                run(args)

    def test_sync_verifies_only_links_that_still_need_updating(self):
        old_row, new_row = self.candidate(1), self.candidate(2)
        old = self.entry(old_row, status="uploaded", video_id="old", video_url="https://www.youtube.com/watch?v=old",
                         playlist_added=True, verified_at="earlier", database_linked_at="earlier")
        new = self.entry(new_row, status="uploaded", video_id="new", video_url="https://www.youtube.com/watch?v=new",
                         playlist_added=True)
        old_row.story["videoUrl"] = old["video_url"]
        self.state.data["channel_id"] = "channel"
        with patch("youtube_upload.sync.fetch_stories", return_value=[old_row.story, new_row.story]), \
                patch("youtube_upload.sync.atomic_json"), \
                patch("youtube_upload.sync.YouTube.connect", return_value=Mock()), \
                patch("youtube_upload.sync.verify_remote", return_value="now") as verify, \
                patch("youtube_upload.sync.apply_links", return_value=1), \
                patch.dict(os.environ, {"YOUTUBE_CHANNEL_ID": "channel"}), redirect_stdout(io.StringIO()):
            self.assertEqual(sync_links(self.state, BOOK, execute=True), 0)
        self.assertEqual(verify.call_args.args[1], [new])
        self.assertEqual(old["verified_at"], "earlier")
        self.assertEqual(new["verified_at"], "now")

    def test_all_book_folder_mapping_requires_whole_name_and_unique_match(self):
        from upload_new_videos import discover_books
        for name in ("שאלות מהחיים 1", "שאלות מהחיים 10", "חיים של תפילה"):
            (self.root / name / "סרטונים").mkdir(parents=True)
        names = ["שאלות מהחיים 1 - שם מלא", "שאלות מהחיים 10 - שם מלא", "חיים של תפילה"]
        self.assertEqual({name for name, _ in discover_books(self.root, names)}, set(names))
        with self.assertRaises(ToolError):
            discover_books(self.root, names + ["שאלות מהחיים 1 - שם נוסף"])

    def test_replacement_uses_content_hash_archives_previous_and_resumes(self):
        row = self.candidate()
        previous = self.entry(row, status="uploaded", video_id="old", video_url="https://www.youtube.com/watch?v=old",
                              playlist_added=True)
        row.story["videoUrl"] = previous["video_url"]
        self.assertEqual(plan(self.videos, [row.story], self.state.data, replace_changed=True)[0].status, "already_uploaded")
        row.path.write_bytes(b"replacement")
        changed = plan(self.videos, [row.story], self.state.data, replace_changed=True)
        self.assertEqual(changed[0].status, "replacement")
        self.assertEqual(self.state.data["entries"][row.story_id]["video_id"], "old")
        self.state.data["entries"]["pilot-2"] = dict(story_id="pilot-2", status="uploaded", video_id="p2", playlist_added=True)
        self.state.data["pilots"][BOOK] = [row.story_id, "pilot-2"]
        args = argparse.Namespace(book=BOOK, limit=1, confirm_pilot_reviewed=True)
        client = Mock()
        client.category.return_value = "27"
        client.upload.side_effect = ToolError("interrupted")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(upload_rows(changed, args, self.state, client), 2)
        current = self.state.data["entries"][row.story_id]
        self.assertEqual(current["previous_uploads"][0]["video_id"], "old")
        self.assertEqual(current["previous_video_url"], previous["video_url"])
        resumed = plan(self.videos, [row.story], self.state.data)
        self.assertEqual(resumed[0].status, "ready")
        client.upload.side_effect = lambda row, entry, state: entry.update(video_id="new")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(upload_rows(resumed, args, self.state, client), 0)
        self.assertEqual(current["video_id"], "new")

    def test_previous_becomes_private_only_after_neon_update_and_failure_is_retryable(self):
        row = self.candidate()
        previous = dict(video_id="old", video_url="https://www.youtube.com/watch?v=old")
        entry = self.entry(row, status="uploaded", video_id="new", video_url="https://www.youtube.com/watch?v=new",
                           previous_video_url=previous["video_url"], playlist_added=True, previous_uploads=[previous])
        row.story["videoUrl"] = previous["video_url"]
        self.state.data["channel_id"] = "channel"
        client = Mock()
        def retire(old, state):
            self.assertTrue(entry.get("database_linked_at"))
            self.assertEqual(row.story["videoUrl"], entry["video_url"])
            old["made_private_at"] = "now"
        with patch("youtube_upload.sync.fetch_stories", side_effect=lambda book: [row.story]), \
                patch("youtube_upload.sync.atomic_json"), patch("youtube_upload.sync.YouTube.connect", return_value=client), \
                patch("youtube_upload.sync.verify_remote", return_value="verified"), \
                patch("youtube_upload.sync.apply_links", side_effect=lambda book, changes: row.story.update(videoUrl=entry["video_url"]) or 1) as apply, \
                patch.dict(os.environ, {"YOUTUBE_CHANNEL_ID": "channel"}), redirect_stdout(io.StringIO()):
            client.make_previous_private.side_effect = ToolError("privacy failure")
            with self.assertRaises(ToolError):
                sync_links(self.state, BOOK, execute=True)
            self.assertTrue(entry.get("database_linked_at"))
            client.make_previous_private.side_effect = retire
            self.assertEqual(sync_links(self.state, BOOK, execute=True), 0)
            self.assertEqual(sync_links(self.state, BOOK, execute=True), 0)
            self.assertEqual(apply.call_count, 1)
            self.assertEqual(client.make_previous_private.call_count, 2)

    def test_privacy_update_preserves_status_settings_and_verifies_result(self):
        self.state.data["channel_id"] = "channel"
        previous = dict(video_id="old")
        status = dict(privacyStatus="public", license="creativeCommon", embeddable=True,
                      publicStatsViewable=True, selfDeclaredMadeForKids=False, containsSyntheticMedia=True,
                      uploadStatus="processed")
        client = self.client([response(data={"items": [{"snippet": {"channelId": "channel"}, "status": status}]}),
                              response(), response(data={"items": [{"status": {"privacyStatus": "private"}}]})])
        client.make_previous_private(previous, self.state)
        sent = client.session.request.call_args_list[1].kwargs
        self.assertEqual(sent["params"], {"part": "status"})
        self.assertEqual(sent["json"]["status"], {**{key: value for key, value in status.items() if key != "uploadStatus"},
                                                  "privacyStatus": "private"})
        self.assertEqual(previous["status_before_private"]["privacyStatus"], "public")
        self.assertIn("made_private_at", previous)

    def test_ai_disclosure_preserves_legacy_metadata_hash(self):
        body, _ = metadata(story())
        original = dict(body, status={key: value for key, value in body["status"].items()
                                     if key != "containsSyntheticMedia"})
        import hashlib
        legacy = hashlib.sha256(json.dumps(original, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(metadata_hash(body), legacy)

    def test_ai_disclosure_preserves_status_and_requires_youtube_acknowledgement(self):
        status = dict(privacyStatus="private", publishAt="2030-01-01T00:00:00Z", license="creativeCommon",
                      embeddable=True, publicStatsViewable=True, selfDeclaredMadeForKids=False,
                      uploadStatus="processed", containsSyntheticMedia=False)
        video = dict(id="video", snippet={"channelId": "channel"}, status=status)
        client = self.client([response(data={"status": {"containsSyntheticMedia": True}})])
        client.disclose_ai(video, "channel")
        sent = client.session.request.call_args.kwargs
        self.assertEqual(sent["params"], {"part": "status"})
        self.assertEqual(sent["json"], {"id": "video", "status": {
            **{key: value for key, value in status.items() if key != "uploadStatus"}, "containsSyntheticMedia": True}})
        with self.assertRaises(ToolError):
            client.disclose_ai(video, "other-channel")
        unconfirmed = self.client([response(data={"status": {}})])
        with self.assertRaises(ToolError):
            unconfirmed.disclose_ai(video, "channel")


if __name__ == "__main__":
    unittest.main()
