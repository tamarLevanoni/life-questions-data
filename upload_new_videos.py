"""Manually process all book folders using the existing YouTube uploader."""
import argparse
import os
import re
import sys
from contextlib import closing
from pathlib import Path

from youtube_upload.__main__ import parser as upload_parser, run as upload
from youtube_upload.api import QuotaError
from youtube_upload.core import DATA_DIR, ROOT, VIDEO_EXTENSIONS, ToolError, fetch_stories
from youtube_upload.state import State
from youtube_upload.sync import sync_links


def discover_books(root, names):
    books = []
    for folder in sorted(root.iterdir()):
        videos = folder / "סרטונים"
        if not videos.is_dir():
            continue
        if folder.is_symlink() or videos.is_symlink():
            raise ToolError(f"תיקיית הסרטונים היא קישור סמלי: {folder.name}")
        matches = [name for name in names if re.fullmatch(re.escape(folder.name) + r"(?:\s*-\s*.+)?", name)]
        if len(matches) != 1 or any(book == matches[0] for book, _ in books):
            raise ToolError(f"לא נמצאה התאמה יחידה לספר ב-Neon: {folder.name}")
        books.append((matches[0], videos))
    if not books:
        raise ToolError("לא נמצאו תיקיות ספרים עם תיקיית סרטונים.")
    return books


def sync_completed(book):
    with State().locked() as state:
        current_ids = {str(story["id"]) for story in fetch_stories(book)}
        ids = {key for key, entry in state.data["entries"].items()
               if key in current_ids and entry.get("book_name") == book and entry.get("status") == "uploaded" and
               entry.get("playlist_added") and (not entry.get("database_linked_at") or
               any(not old.get("made_private_at") for old in entry.get("previous_uploads", [])))}
        if ids:
            sync_links(state, book, execute=True, completed_only=True, story_ids=ids)


def main():
    os.chdir(ROOT)
    from load_to_db import load_dotenv, psycopg2
    load_dotenv()
    cli = argparse.ArgumentParser(description="סריקה ידנית של כל הספרים. ברירת מחדל: בדיקה בלבד.")
    cli.add_argument("--books-dir", type=Path, default=Path.home() / "Library/CloudStorage/OneDrive-Personal/ספרי שאלות מהחיים")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--execute", action="store_true", help="העלאות פרטיות, קהל לא לילדים ועדכון קישורים ב-Neon")
    mode.add_argument("--dry-run", action="store_true", help="בדיקה בלבד")
    cli.add_argument("--confirm-pilot-reviewed", action="store_true", help="שני סרטוני הניסיון נבדקו ביוטיוב")
    cli.add_argument("--replace-changed", action="store_true", help="גם החלפת תוכן שהשתנה והפיכת ההעלאה הקודמת לפרטית")
    args = cli.parse_args()
    if args.execute and not args.confirm_pilot_reviewed:
        raise ToolError("נדרש --confirm-pilot-reviewed לאחר בדיקת שני סרטוני הניסיון.")
    with closing(psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=10)) as conn:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '30s'")
            cur.execute('SELECT name FROM books ORDER BY "orderIndex", name')
            names = [row[0] for row in cur.fetchall()]
    # Resolve all folder names before the first upload. No guessed book names.
    books = discover_books(args.books_dir.expanduser(), names)
    failed = False
    for book, videos in books:
        quota = False
        print(f"\n{book}")
        count = sum(path.suffix.lower() in VIDEO_EXTENSIONS for path in videos.iterdir())
        try:
            if count:
                flags = ["upload" if args.execute else "preview", "--book", book,
                         "--videos-dir", str(videos), "--limit", str(count),
                         "--output", str(DATA_DIR / (videos.parent.name + ".csv"))]
                if args.execute:
                    flags += ["--execute", "--confirm-upload", "--confirm-not-made-for-kids", "--confirm-pilot-reviewed"]
                task = upload_parser().parse_args(flags)
                task.replace_changed = args.replace_changed
                failed = bool(upload(task)) or failed
            else:
                print("אין קובצי וידאו; ייבדקו קישורים מהמעקב בלבד.")
        except ToolError as error:
            print(str(error), file=sys.stderr)
            failed = True
            quota = isinstance(error, QuotaError)
        # Sync completed uploads even after a partial failure or a quota rejection.
        if args.execute:
            try:
                sync_completed(book)
            except ToolError as error:
                print(str(error), file=sys.stderr)
                failed = True
                quota = quota or isinstance(error, QuotaError)
        if quota:
            print("YouTube החזיר מגבלת העלאה/קצב; ההרצה נעצרה.", file=sys.stderr)
            break
    return 2 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    except ToolError as error:
        print(str(error), file=sys.stderr)
        code = 1
    except KeyboardInterrupt:
        print("ההרצה הופסקה; המעקב נשמר להמשך ידני.", file=sys.stderr)
        code = 130
    except Exception as error:
        print(f"ההרצה נכשלה ({type(error).__name__}); פרטי גישה הוסתרו.", file=sys.stderr)
        code = 1
    raise SystemExit(code)
