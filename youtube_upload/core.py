from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import stat
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / ".youtube"
DEFAULT_BOOK = "שאלות מהחיים 5"
INTRO = ('מתוך סדרת הספרים "שאלות מהחיים" מאת הרב איתן שנרב, המציגה שאלות '
         'הלכתיות מחיי היום-יום דרך סיפורים ומקרים מעשיים.')
CALL_TO_ACTION = "רוצה לקרוא את התשובה המלאה? כנס עכשיו!"
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mpeg", ".mpg"}
CSV_HEADERS = ["מספר סרטון", "שם קובץ", "מזהה סיפור", "כותרת ביוטיוב",
               "תיאור מלא", "קישור לסיפור", "סטטוס התאמה", "הודעות שגיאה"]


class ToolError(Exception):
    """Only deliberate, secret-free messages may be displayed by the CLI."""


def fetch_stories(book_name: str) -> list[dict]:
    # Reuse the existing project's driver/configuration; one connection, no ORM
    # or second datasource. Importing load_to_db never invokes its loader.
    from load_to_db import psycopg2
    from psycopg2.extras import RealDictCursor

    if not os.environ.get("DATABASE_URL"):
        raise ToolError("יש להגדיר DATABASE_URL בחיבור הקיים של הפרויקט.")
    try:
        conn = psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=10)
        try:
            conn.set_session(readonly=True)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SET LOCAL statement_timeout = '30s'")
                cur.execute('SELECT id FROM books WHERE name = %s', (book_name,))
                books = cur.fetchall()
                if len(books) != 1:
                    raise ToolError("BOOK_NAME חייב להתאים בדיוק לספר אחד במסד; בדקו את שם הספר.")
                cur.execute('''
                    SELECT s.id, s."storyOrder", s.title, s."storyBody",
                           s."conceptsFromIndex", s."keywordsFromIndex",
                           s."keywordsAi", s."videoUrl", t.name AS "topicName"
                    FROM stories s
                    JOIN books b ON s."bookId" = b.id
                    LEFT JOIN topics t ON s."topicId" = t.id
                    WHERE b.name = %s ORDER BY s."storyOrder"
                ''', (book_name,))
                return [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()
    except psycopg2.Error:
        raise ToolError("קריאת Neon נכשלה; בדקו חיבור והרשאות. פרטי החיבור הוסתרו.") from None


def tags_for(story: dict) -> list[str]:
    tags = []
    values = ["שאלות מהחיים", "הרב איתן שנרב", story.get("topicName")]
    for key in ("conceptsFromIndex", "keywordsFromIndex", "keywordsAi"):
        value = story.get(key) or []
        values.extend(value if isinstance(value, list) else [value])
    for value in values:
        if isinstance(value, str) and value.strip() and value.strip() not in tags:
            tags.append(value.strip())
    return tags


def metadata(story: dict) -> tuple[dict, list[str]]:
    errors = []
    original = story.get("title") or ""
    body = story.get("storyBody") or ""
    title = original + " | שאלות מהחיים"
    link = "https://stories.th-lod.org/story/" + quote(str(story["id"]), safe="")
    description = INTRO + "\n\n" + body + "\n\n" + CALL_TO_ACTION + "\n" + link
    if not original.strip():
        errors.append("חסרה כותרת מקורית")
    if not body.strip():
        errors.append("חסר גוף סיפור")
    if len(title) > 100:
        errors.append("כותרת חורגת מ-100 תווים; לא קוצרה")
    if any((unicodedata.category(c) in {"So", "Cs", "Cc"}) or
           (unicodedata.category(c) == "Pd" and c != "-") or c in "−│┃" for c in original):
        errors.append("כותרת המקור מכילה תו דקורטיבי, אימוג'י או מקף שאינו רגיל; נדרשת בדיקה")
    if any(c in title or c in description for c in "<>"):
        errors.append("כותרת או תיאור מכילים < או > האסורים ב-YouTube")
    if len(description) > 5000:
        errors.append("תיאור חורג מ-5,000 תווים; לא קוצר")
    if len(description.encode("utf-8")) > 5000:
        errors.append("תיאור חורג מ-5,000 בתים ב-UTF-8 לפי מגבלת ה-API; לא קוצר")
    tags = tags_for(story)
    tag_length = sum(len(t) + (2 if " " in t else 0) for t in tags) + max(0, len(tags) - 1)
    if tag_length > 500 or any("<" in t or ">" in t for t in tags):
        errors.append("תגיות אינן תקינות או חורגות מ-500 תווים; נדרשת בדיקה")
    return {"snippet": {"title": title, "description": description, "tags": tags,
                         "defaultLanguage": "he", "defaultAudioLanguage": "he"},
            "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": True}}, errors


@dataclass
class Candidate:
    path: Path
    order: int | None
    story: dict | None = None
    body: dict = field(default_factory=dict)
    status: str = "ready"
    errors: list[str] = field(default_factory=list)
    replacement_fingerprint: dict | None = None

    @property
    def story_id(self):
        return str(self.story["id"]) if self.story else ""


def plan(videos_dir: Path, stories: list[dict], state: dict,
         allow_existing_orders: set[int] | None = None, *, book_name=None, replace_changed=False) -> list[Candidate]:
    if not videos_dir.is_dir():
        raise ToolError("VIDEOS_DIR חייב להפנות לתיקיית סרטונים קיימת.")
    files = sorted(p for p in videos_dir.iterdir() if p.suffix.lower() in VIDEO_EXTENSIONS)
    if not files:
        raise ToolError("לא נמצאו קובצי וידאו בתיקייה (הסריקה אינה רקורסיבית).")
    by_order = defaultdict(list)
    for story in stories:
        by_order[story["storyOrder"]].append(story)
    rows = [Candidate(p, int(p.stem) if re.fullmatch(r"[0-9]{1,9}", p.stem) and int(p.stem) > 0
                      else None) for p in files]
    for row in rows:
        if is_cloud_only(row.path):
            row.status = "cloud_only"
            row.errors.append("הקובץ נמצא בענן בלבד; דולג ללא הורדה")
    counts = Counter(r.order for r in rows if r.order is not None and r.status != "cloud_only")
    for row in rows:
        if row.status == "cloud_only":
            continue
        if row.order is None:
            row.errors.append("שם הקובץ חייב להיות מספר סיפור חיובי בלבד")
        elif counts[row.order] > 1:
            row.errors.append("מספר כפול בקובצי הווידאו")
        matches = by_order.get(row.order, [])
        if len(matches) != 1:
            row.errors.append("לא נמצאה התאמה יחידה לפי storyOrder")
        else:
            row.story = matches[0]
            if book_name and any(entry.get("book_name") == book_name and entry.get("story_order") == row.order and
                                 entry["story_id"] != row.story_id for entry in state.get("entries", {}).values()):
                row.status = "invalid"
                row.errors.append("מזהה הסיפור השתנה באותו מספר; נדרשת בדיקה לפני שימוש בסרטון הקיים")
                continue
            row.body, errors = metadata(row.story)
            row.errors.extend(errors)
            entry = state.get("entries", {}).get(row.story_id, {})
            # An authorized replacement may still be uploading while Neon points
            # at the previous version. Continue that same session on a later run.
            replacing = (entry.get("previous_uploads") and
                         row.story.get("videoUrl") == entry.get("previous_video_url"))
            if (replace_changed and entry.get("status") == "uploaded" and entry.get("playlist_added") and
                    entry.get("fingerprint") and row.path.is_file() and not row.path.is_symlink() and row.path.stat().st_size):
                identity = fingerprint(row.path)
                if identity != entry["fingerprint"]:
                    row.status = "replacement"
                    row.replacement_fingerprint = identity
                    if row.story.get("videoUrl") not in (None, entry.get("video_url")):
                        row.errors.append("הקישור ב-Neon שונה מהסרטון שבמעקב; ההחלפה נחסמה")
            if row.status == "replacement":
                pass
            elif row.story.get("videoUrl") and row.order not in (allow_existing_orders or set()) and not replacing:
                row.status = "already_uploaded"
                row.errors.append("כבר קיים videoUrl ב-Neon; לא תתבצע העלאה")
            elif entry.get("video_id"):
                row.status = "already_uploaded" if entry.get("playlist_added") else "playlist_pending"
            elif entry.get("status") in {"initiating", "needs_review"}:
                row.errors.append("מצב העלאה לא ודאי; נדרשת בדיקה ידנית בקובץ המעקב וב-YouTube")
            elif entry.get("session_url"):
                row.status = "resumable"
        if row.path.is_symlink() or not row.path.is_file():
            row.errors.append("הקובץ אינו קובץ רגיל או שהוא קישור סמלי")
        elif row.path.stat().st_size == 0:
            row.errors.append("קובץ ריק")
        if row.errors and row.status != "already_uploaded":
            row.status = "invalid"
    return sorted(rows, key=lambda r: (r.order is None, r.order or 0, r.path.name))


def write_preview(rows: list[Candidate], output: Path) -> None:
    # CSV values are kept exact, including original newlines in storyBody.
    with output.open("w", encoding="utf-8-sig", newline="") as stream:
        os.chmod(output, 0o600)
        writer = csv.writer(stream)
        writer.writerow(CSV_HEADERS)
        for row in rows:
            snippet = row.body.get("snippet", {})
            writer.writerow([row.order or "", row.path.name, row.story_id, snippet.get("title", ""),
                             snippet.get("description", ""),
                             "https://stories.th-lod.org/story/" + quote(row.story_id, safe="") if row.story else "",
                             row.status, "; ".join(row.errors)])


def is_cloud_only(path: Path) -> bool:
    return bool(getattr(path.stat(), "st_flags", 0) & getattr(stat, "SF_DATALESS", 0x40000000))


def fingerprint(path: Path) -> dict:
    if is_cloud_only(path):
        raise ToolError(f"{path.name}: הקובץ נמצא בענן בלבד; דולג ללא הורדה.")
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ToolError(f"{path.name}: קובץ הסרטון השתנה במהלך הבדיקה; המתינו לסיום הסנכרון והריצו שוב.")
    return {"sha256": digest.hexdigest(), "size": after.st_size}


def file_signature(stat) -> list[int]:
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def metadata_hash(body: dict) -> str:
    # Disclosure can be updated independently; keep legacy upload hashes valid.
    body = dict(body, status={key: value for key, value in body["status"].items()
                             if key != "containsSyntheticMedia"})
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
