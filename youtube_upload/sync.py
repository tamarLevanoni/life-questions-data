"""Explicitly authorized videoUrl updates; normal upload/preview remain read-only."""
from __future__ import annotations

import os
from collections import Counter

from .api import YouTube
from .core import DATA_DIR, ToolError, fetch_stories, metadata, metadata_hash
from .state import atomic_json, now


def link_plan(entries: list[dict], stories: list[dict]) -> list[dict]:
    by_id = {str(s["id"]): s for s in stories}
    changes = []
    for entry in entries:
        story = by_id.get(entry["story_id"])
        target = "https://www.youtube.com/watch?v=" + (entry.get("video_id") or "")
        if (not story or story["storyOrder"] != entry["story_order"] or not entry.get("video_id") or
                entry.get("video_url") != target or entry.get("status") != "uploaded" or not entry.get("playlist_added")):
            raise ToolError("לא כל הסרטונים הושלמו או שההתאמה השתנתה; עדכון Neon נחסם.")
        previous = entry.get("previous_video_url")
        if story.get("videoUrl") not in (previous, target):
            raise ToolError("קישור ב-Neon השתנה מאז תחילת ההעלאה; עדכון אוטומטי נחסם.")
        changes.append({"story_id": entry["story_id"], "story_order": entry["story_order"],
                        "old_url": previous, "new_url": target,
                        "already_linked": story.get("videoUrl") == target})
    return changes


def verify_remote(client, entries, stories):
    by_story = {str(s["id"]): s for s in stories}
    actual = {}
    ids = [e["video_id"] for e in entries]
    for offset in range(0, len(ids), 50):
        for video in client.get("videos", part="snippet,status", id=",".join(ids[offset:offset + 50])).get("items", []):
            actual[video["id"]] = video
    memberships = {}
    for playlist in {e["playlist_id"] for e in entries}:
        memberships[playlist] = Counter(item["snippet"]["resourceId"].get("videoId")
                                        for item in client.pages("playlistItems", part="snippet",
                                                                 playlistId=playlist, maxResults=50))
    report = {"verified_at": now(), "videos": []}
    for entry in entries:
        video = actual.get(entry["video_id"], {})
        snippet = video.get("snippet", {})
        status = video.get("status", {})
        expected, errors = metadata(by_story[entry["story_id"]])
        expected["snippet"]["categoryId"] = snippet.get("categoryId")
        checks = [not errors, metadata_hash(expected) == entry["metadata_hash"],
                  snippet.get("channelId") == os.environ.get("YOUTUBE_CHANNEL_ID"),
                  status.get("privacyStatus") == "private", status.get("selfDeclaredMadeForKids") is False,
                  status.get("uploadStatus") in {"uploaded", "processed"},
                  memberships[entry["playlist_id"]][entry["video_id"]] == 1]
        check_names = ["metadata_valid", "metadata_hash", "channel", "privacy", "audience", "upload_status", "playlist_membership"]
        for key in ("title", "description"):
            checks.append(snippet.get(key) == expected["snippet"][key])
            check_names.append(key)
        checks.append(sorted(snippet.get("tags", [])) == sorted(expected["snippet"]["tags"]))
        check_names.append("tags")
        for key in ("defaultLanguage", "defaultAudioLanguage"):
            checks.append(snippet.get(key) in {"he", "iw"})
            check_names.append(key)
        report["videos"].append({"story_order": entry["story_order"], "video_url": entry["video_url"],
                                 "metadata_matches": all(checks), "privacy": status.get("privacyStatus"),
                                 "youtube_status": status.get("uploadStatus"),
                                 "differences": [name for name, passed in zip(check_names, checks) if not passed]})
    atomic_json(DATA_DIR / "verification.json", report)
    if not all(item["metadata_matches"] for item in report["videos"]):
        raise ToolError("אימות YouTube נכשל; ראו .youtube/verification.json. לא עודכן Neon.")
    return report["verified_at"]


def apply_links(book: str, changes: list[dict]) -> int:
    from load_to_db import psycopg2
    from psycopg2.extras import RealDictCursor

    conn = None
    try:
        conn = psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=10)
        conn.set_session(readonly=False)
        with conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SET LOCAL statement_timeout = '30s'")
                cur.execute("SET LOCAL lock_timeout = '5s'")
                cur.execute('''SELECT s.id, s."storyOrder", s."videoUrl"
                               FROM stories s JOIN books b ON s."bookId" = b.id
                               WHERE b.name = %s AND s.id = ANY(%s)
                               ORDER BY s.id FOR UPDATE OF s''',
                            (book, [row["story_id"] for row in changes]))
                current = {str(row["id"]): row for row in cur.fetchall()}
                for row in changes:
                    found = current.get(row["story_id"])
                    if (not found or found["storyOrder"] != row["story_order"] or
                            found["videoUrl"] not in (row["old_url"], row["new_url"])):
                        raise ToolError("נתוני Neon השתנו במהלך הבדיקה; העסקה בוטלה ללא עדכון קישורים.")
                count = 0
                for row in changes:
                    if current[row["story_id"]]["videoUrl"] == row["new_url"]:
                        continue
                    cur.execute('''UPDATE stories SET "videoUrl" = %s
                                   WHERE id = %s AND "videoUrl" IS NOT DISTINCT FROM %s''',
                                (row["new_url"], row["story_id"], row["old_url"]))
                    if cur.rowcount != 1:
                        raise ToolError("עדכון קישור לא הושלם; העסקה בוטלה ללא עדכון קישורים.")
                    count += 1
        return count
    except psycopg2.Error:
        raise ToolError("עדכון Neon נכשל והעסקה בוטלה; פרטי החיבור הוסתרו.") from None
    finally:
        if conn:
            conn.close()


def sync_links(state, book, execute=False, completed_only=False, story_ids=None):
    entries = [e for e in state.data["entries"].values() if e.get("book_name") == book]
    if story_ids is not None:
        entries = [e for e in entries if e["story_id"] in story_ids]
    if completed_only:
        entries = [e for e in entries if e.get("status") == "uploaded" and e.get("video_id") and e.get("playlist_added")]
    if not entries:
        raise ToolError("אין העלאות מקומיות לספר זה; לא שונה מידע במסד.")
    stories = fetch_stories(book)
    changes = link_plan(entries, stories)
    atomic_json(DATA_DIR / "neon-links.json", {"created_at": now(), "book": book, "changes": changes})
    pending = sum(not row["already_linked"] for row in changes)
    print(f"תוכנית עדכון נשמרה ב-.youtube/neon-links.json; {pending} קישורים ממתינים לעדכון.")
    if not execute:
        print("מצב בדיקה בלבד; לא שונה מידע ב-Neon או ב-YouTube.")
        return 0
    retire = [entry for entry in entries if any(not old.get("made_private_at")
                                               for old in entry.get("previous_uploads", []))]
    if not pending and not retire:
        print("כל הקישורים כבר מעודכנים ב-Neon.")
        return 0
    pending_ids = {row["story_id"] for row in changes if not row["already_linked"]}
    pending_entries = [entry for entry in entries if entry["story_id"] in pending_ids]
    channel = os.environ.get("YOUTUBE_CHANNEL_ID")
    if not channel or state.data.get("channel_id") != channel:
        raise ToolError("מזהה הערוץ אינו תואם לקובץ המעקב; עדכון Neon נחסם.")
    client = YouTube.connect()
    try:
        client.check_channel(channel)
        verified = verify_remote(client, pending_entries, stories) if pending_entries else None
        count = apply_links(book, changes) if pending else 0
        for entry in pending_entries:
            entry["database_linked_at"] = now()
            entry["verified_at"] = verified
        state.save()
        # Only retire old versions after the new link committed. A later manual
        # run retries this step without starting another upload.
        for entry in retire:
            if not entry.get("verified_at"):
                entry["verified_at"] = verify_remote(client, [entry], stories)
                state.save()
            for previous in entry["previous_uploads"]:
                if not previous.get("made_private_at"):
                    client.make_previous_private(previous, state)
    finally:
        client.close()
    print(f"עודכנו {count} קישורי videoUrl ב-Neon; שדות אחרים לא שונו.")
    return 0
