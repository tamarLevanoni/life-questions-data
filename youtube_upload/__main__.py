from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from pathlib import Path

from .core import (DATA_DIR, DEFAULT_BOOK, Candidate, ToolError,
                   fetch_stories, file_signature, fingerprint, metadata_hash, plan, write_preview)
from .state import State, now


def positive(value):
    try:
        number = int(value)
        if number > 0:
            return number
    except (TypeError, ValueError):
        pass
    raise argparse.ArgumentTypeError("יש לבחור מספר שלם חיובי")


def env_dry_run():
    value = os.environ.get("DRY_RUN", "true").strip().lower()
    if value not in {"true", "false", "1", "0"}:
        raise ToolError("DRY_RUN חייב להיות true או false.")
    return value in {"true", "1"}


def parser():
    cli = argparse.ArgumentParser(description="התאמת סיפורי Neon והעלאה פרטית ל-YouTube. ברירת מחדל: בדיקה בלבד.")
    commands = cli.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("auth", help="חיבור OAuth ראשון דרך דפדפן מקומי")
    auth.add_argument("--confirm-auth", action="store_true", help="אישור מפורש לבקשת הרשאות YouTube")
    sync = commands.add_parser("sync-links", help="תכנון או עדכון מאושר של videoUrl בלבד ב-Neon")
    sync.add_argument("--book", default=os.environ.get("BOOK_NAME", DEFAULT_BOOK))
    sync.add_argument("--execute", action="store_true")
    sync.add_argument("--dry-run", action="store_true")
    sync.add_argument("--confirm-update-neon", action="store_true", help="אישור מפורש לכתיבת הקישורים החדשים במסד")
    sync.add_argument("--completed-only", action="store_true", help="עדכון רק של הסרטונים שהושלמו, כשאחרים עדיין ממתינים")
    for name in ("preview", "upload"):
        sub = commands.add_parser(name)
        sub.add_argument("--book", default=os.environ.get("BOOK_NAME", DEFAULT_BOOK))
        sub.add_argument("--playlist", help="לתאימות בלבד: אם נמסר, חייב להיות זהה לשם הספר המלא ב-Neon")
        sub.add_argument("--story", type=positive, action="append", default=[], help="טיפול רק במספר סיפור מסוים; אפשר לחזור על הדגל")
        sub.add_argument("--videos-dir", default=os.environ.get("VIDEOS_DIR"))
        sub.add_argument("--output", type=Path, default=DATA_DIR / "preview.csv")
        sub.add_argument("--limit", type=positive, default=os.environ.get("UPLOAD_LIMIT", "2"))
        sub.add_argument("--allow-existing-video-url-for", type=positive, action="append", default=[],
                         help="מספר סיפור שאושר במפורש להעלאה חדשה למרות videoUrl קיים במסד; אפשר לחזור על הדגל")
        if name == "upload":
            mode = sub.add_mutually_exclusive_group()
            mode.add_argument("--execute", action="store_true", help="בקשת העלאה בפועל, בכפוף לאישורים")
            mode.add_argument("--dry-run", action="store_true", help="בדיקה בלבד גם אם DRY_RUN=false")
            sub.add_argument("--confirm-upload", action="store_true", help="אישור העלאות פרטיות ויצירה/מילוי הפלייליסט")
            sub.add_argument("--confirm-not-made-for-kids", action="store_true", help="אישור הגדרת קהל: הסרטונים אינם מיועדים לילדים")
            sub.add_argument("--confirm-pilot-reviewed", action="store_true", help="אישור שנבדקו שני סרטוני הניסיון ביוטיוב, להמשך העלאות")
    return cli


def upload_rows(rows: list[Candidate], args, state, api):
    from .api import QuotaError

    entries = state.data["entries"]
    pilot = state.data["pilots"].setdefault(args.book, [])
    completed = {key for keys in state.data["pilots"].values() for key in keys
                 if entries.get(key, {}).get("playlist_added") or
                 any(old.get("playlist_added") for old in entries.get(key, {}).get("previous_uploads", []))}
    if args.confirm_pilot_reviewed and len(completed) < 2:
        raise ToolError("יש להשלים שני סרטוני ניסיון לפני אישור העלאה רחבה.")
    bulk = args.confirm_pilot_reviewed and len(completed) >= 2
    targets = [row for row in rows if row.status in {"ready", "resumable", "playlist_pending", "replacement"}]
    if not bulk:
        # Reserve at most two distinct stories across ALL runs, including crashes.
        available = [row for row in targets if row.story_id not in pilot][:max(0, 2 - len(pilot))]
        targets = [row for row in targets if row.story_id in pilot or row in available]
    targets = targets[:args.limit]
    if not targets:
        print("אין סרטונים נוספים להעלאה במסגרת ההרשאות; לאחר בדיקת שני סרטוני הניסיון נדרש --confirm-pilot-reviewed.")
        return 0
    category = api.category(os.environ.get("YOUTUBE_REGION_CODE", "IL"))
    # Fingerprint all selected files before making any YouTube mutation.
    prepared = []
    for row in targets:
        row.body["snippet"]["categoryId"] = category
        old = entries.get(row.story_id)
        replacing = row.status == "replacement"
        if old and old.get("video_id") and not replacing:
            prepared.append((row, old))  # Only repair playlist membership.
            continue
        identity = fingerprint(row.path)
        digest = metadata_hash(row.body)
        history = None
        if replacing:
            if (not bulk or not old or old.get("status") != "uploaded" or not old.get("playlist_added") or
                    old.get("book_name") != args.book or old.get("story_order") != row.order or
                    identity != row.replacement_fingerprint or identity == old.get("fingerprint") or
                    row.story.get("videoUrl") not in (None, old.get("video_url"))):
                raise ToolError("החלפת הסרטון אינה תואמת למעקב, לקובץ או לקישור; נדרשת בדיקה.")
            history = old.get("previous_uploads", []) + [
                {key: value for key, value in old.items() if key != "previous_uploads"}]
            old = None
        if old:
            if (old.get("fingerprint") != identity or old.get("metadata_hash") != digest or
                    old.get("book_name") != args.book or old.get("story_order") != row.order):
                raise ToolError("קובץ או נתוני סיפור השתנו מאז תחילת ההעלאה; נדרשת בדיקה ידנית.")
        else:
            if any(e.get("fingerprint") == identity for e in entries.values()):
                raise ToolError("תוכן הקובץ כבר מופיע במעקב של סיפור אחר; ההעלאה נחסמה.")
            old = {"story_id": row.story_id, "story_order": row.order, "book_name": args.book,
                   "file_path": str(row.path.resolve()), "fingerprint": identity,
                   "metadata_hash": digest, "status": "prepared", "created_at": now(),
                   "previous_video_url": row.story.get("videoUrl"),
                   "video_id": None, "video_url": None, "uploaded_at": None, "playlist_added": False}
            if history:
                old["previous_uploads"] = history
            entries[row.story_id] = old
        if not bulk and row.story_id not in pilot:
            pilot.append(row.story_id)
        old["file_signature"] = file_signature(row.path.stat())
        old["file_path"] = str(row.path.resolve())
        prepared.append((row, old))
    state.save()
    playlist = api.playlist(args.book, state, args.book)
    failed = False
    for row, entry in prepared:
        print(f"סיפור {row.order}: {'השלמת פלייליסט' if entry.get('video_id') else 'העלאה פרטית'}")
        try:
            if not entry.get("video_id"):
                api.upload(row, entry, state)
            api.add_to_playlist(playlist, entry, state)
            entry.pop("last_error", None)
            state.save()
            print(f"סיפור {row.order}: הושלם. {entry['video_url']}")
        except ToolError as error:
            entry["last_error"] = str(error)
            entry["last_error_at"] = now()
            state.save()
            if isinstance(error, QuotaError):
                raise
            print(f"סיפור {row.order}: {error}", file=sys.stderr)
            failed = True
    return 2 if failed else 0


def run(args):
    state = State()
    with state.locked():
        if args.command == "auth":
            if not args.confirm_auth:
                raise ToolError("חיבור לחשבון מחייב --confirm-auth; לא בוצע חיבור.")
            from .api import authenticate
            authenticate()
            print("החיבור נשמר מקומית ב-.youtube/token.json; לא הועלו סרטונים.")
            return 0
        if args.command == "sync-links":
            from .sync import sync_links
            execute = not args.dry_run and (args.execute or not env_dry_run())
            if execute and not args.confirm_update_neon:
                raise ToolError("עדכון Neon מחייב --confirm-update-neon; לא שונה מידע במסד.")
            return sync_links(state, args.book, execute, args.completed_only)
        execute = args.command == "upload" and not args.dry_run and (args.execute or not env_dry_run())
        if execute:
            if not args.confirm_upload or not args.confirm_not_made_for_kids:
                raise ToolError("להעלאה נדרשים --confirm-upload וגם --confirm-not-made-for-kids; לא בוצעה פעולה ב-YouTube.")
            channel_id = os.environ.get("YOUTUBE_CHANNEL_ID", "").strip()
            if not channel_id:
                raise ToolError("להעלאה בפועל יש להגדיר YOUTUBE_CHANNEL_ID כדי לוודא את ערוץ היעד.")
            if state.data.get("channel_id") and state.data["channel_id"] != channel_id:
                raise ToolError("קובץ המעקב משויך לערוץ אחר; אין להחליף ערוץ או לאפס מעקב.")
        if not args.videos_dir:
            raise ToolError("יש להגדיר VIDEOS_DIR או --videos-dir עם נתיב מקומי לתיקיית הסרטונים.")
        if args.playlist is not None and args.playlist != args.book:
            raise ToolError("שם הפלייליסט חייב להיות שם הספר המלא כפי שהוא מופיע ב-Neon; השמיטו את --playlist.")
        output = args.output.expanduser().resolve()
        if output.suffix.lower() != ".csv":
            raise ToolError("קובץ התצוגה המקדימה חייב להסתיים ב-.csv.")
        rows = plan(Path(args.videos_dir).expanduser(), fetch_stories(args.book), state.data,
                    set(args.allow_existing_video_url_for), book_name=args.book,
                    replace_changed=getattr(args, "replace_changed", False))
        if args.story:
            selected = set(args.story)
            if selected - {row.order for row in rows}:
                raise ToolError("לא נמצא קובץ וידאו לכל מספרי הסיפורים שביקשתם.")
            rows = [row for row in rows if row.order in selected]
        write_preview(rows, output)
        counts = Counter(row.status for row in rows)
        print(f"נוצר CSV: {output}")
        print(" | ".join(f"{status}: {count}" for status, count in sorted(counts.items())))
        if not execute:
            print("מצב בדיקה בלבד; לא התבצע חיבור ל-YouTube או שינוי במסד.")
            return 2 if counts["invalid"] else 0
        if not any(row.status in {"ready", "resumable", "playlist_pending", "replacement"} for row in rows):
            print("אין סרטונים תקינים שממתינים להעלאה.")
            return 2 if counts["invalid"] else 0
        from .api import YouTube
        api = YouTube.connect()
        try:
            api.check_channel(channel_id)
            state.data["channel_id"] = channel_id
            state.save()
            result = upload_rows(rows, args, state, api)
            return result or (2 if counts["invalid"] else 0)
        finally:
            api.close()


def main():
    try:
        from load_to_db import load_dotenv
        load_dotenv()
        args = parser().parse_args()
        return run(args)
    except ToolError as error:
        print(f"שגיאה: {error}", file=sys.stderr)
    except KeyboardInterrupt:
        print("התהליך הופסק; מצב ההעלאות נשמר. הריצו שוב באותם הגדרות.", file=sys.stderr)
        return 130
    except Exception as error:
        # Library exceptions can contain DSNs, OAuth tokens, session URLs or bodies.
        print(f"הפעולה נכשלה ({type(error).__name__}); פרטי התקלה הוסתרו להגנת פרטי הגישה. בדקו הגדרות וקבצים.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
