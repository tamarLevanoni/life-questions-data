from __future__ import annotations

import csv
import hashlib
import json
import os
import re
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
            "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False}}, errors


@dataclass
class Candidate:
    path: Path
    order: int | None
    story: dict | None = None
    body: dict = field(default_factory=dict)
    status: str = "ready"
    errors: list[str] = field(default_factory=list)

    @property
    def story_id(self):
        return str(self.story["id"]) if self.story else ""


def plan(videos_dir: Path, stories: list[dict], state: dict,
         allow_existing_orders: set[int] | None = None) -> list[Candidate]:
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
    counts = Counter(r.order for r in rows if r.order is not None)
    for row in rows:
        if row.order is None:
            row.errors.append("שם הקובץ חייב להיות מספר סיפור חיובי בלבד")
        elif counts[row.order] > 1:
            row.errors.append("מספר כפול בקובצי הווידאו")
        matches = by_order.get(row.order, [])
        if len(matches) != 1:
            row.errors.append("לא נמצאה התאמה יחידה לפי storyOrder")
        else:
            row.story = matches[0]
            row.body, errors = metadata(row.story)
            row.errors.extend(errors)
            entry = state.get("entries", {}).get(row.story_id, {})
            if row.story.get("videoUrl") and row.order not in (allow_existing_orders or set()):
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


def fingerprint(path: Path) -> dict:
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ToolError("קובץ הסרטון השתנה במהלך הבדיקה; ההעלאה נעצרה.")
    return {"sha256": digest.hexdigest(), "size": after.st_size}


def file_signature(stat) -> list[int]:
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def metadata_hash(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
