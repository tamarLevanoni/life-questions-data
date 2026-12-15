from __future__ import annotations

import json
import mimetypes
import os
import random
import re
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .core import DATA_DIR, ToolError, file_signature, is_cloud_only
from .state import atomic_json, now, private_dir

SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
BASE = "https://www.googleapis.com/youtube/v3/"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
CHUNK = 8 * 1024 * 1024  # Multiple of 256 KiB, constant across a session.
RETRIES = 5
QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded",
                 "rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceededUnreg"}
SAFE_REASONS = QUOTA_REASONS | {"forbidden", "insufficientPermissions", "authError",
                                "invalidTitle", "invalidDescription", "invalidTags",
                                "invalidCategoryId", "playlistForbidden", "videoNotFound"}


class Rejected(ToolError):
    """A definitive HTTP rejection, as opposed to an unknown mutation outcome."""


class QuotaError(Rejected):
    pass


class Retryable(ToolError):
    def __init__(self, retry_after=0):
        super().__init__("תקלה זמנית בתקשורת עם YouTube; נשמר מצב להמשך.")
        self.retry_after = retry_after


def pause(attempt, retry_after=0):
    time.sleep(max(min(2 ** attempt + random.random(), 32), retry_after))


def retry_after(response):
    value = response.headers.get("Retry-After", "0")
    try:
        return max(0, float(value))
    except ValueError:
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError):
            return 0


def valid_session(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "www.googleapis.com" or
            parts.path != "/upload/youtube/v3/videos"):
        raise ToolError("כתובת resumable בקובץ המעקב אינה תקינה; נדרשת בדיקה ידנית.")
    return url


def authenticate():
    from google_auth_oauthlib.flow import InstalledAppFlow

    private_dir(DATA_DIR)
    secrets = DATA_DIR / "client_secret.json"
    if not secrets.is_file():
        raise ToolError("יש לשמור אישורי OAuth מסוג Desktop app ב-.youtube/client_secret.json.")
    secrets.chmod(0o600)
    flow = InstalledAppFlow.from_client_secrets_file(str(secrets), [SCOPE])
    flow.run_local_server(host="localhost", port=0, open_browser=True, timeout_seconds=300,
                          authorization_prompt_message="יש לאשר את החיבור בחלון הדפדפן שנפתח.",
                          success_message="החיבור הושלם. ניתן לסגור את החלון.",
                          access_type="offline", prompt="consent")
    atomic_json(DATA_DIR / "token.json", json.loads(flow.credentials.to_json()))


class YouTube:
    def __init__(self, session):
        self.session = session

    @classmethod
    def connect(cls):
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import AuthorizedSession, Request

        token = DATA_DIR / "token.json"
        if not token.exists():
            raise ToolError("נדרש חיבור ראשון: python -m youtube_upload auth --confirm-auth")
        credentials = Credentials.from_authorized_user_file(str(token))
        if (not credentials.has_scopes([SCOPE]) or
                (credentials.granted_scopes is not None and SCOPE not in credentials.granted_scopes)):
            raise ToolError("לא אושרה הרשאת YouTube הנדרשת לפלייליסטים ולהעלאה; חברו מחדש.")
        if not credentials.valid:
            if not credentials.refresh_token:
                raise ToolError("חיבור YouTube פג; יש להריץ auth מחדש.")
            credentials.refresh(Request())
        atomic_json(token, json.loads(credentials.to_json()))
        return cls(AuthorizedSession(credentials))

    def close(self):
        credentials = getattr(self.session, "credentials", None)
        try:
            if credentials:
                atomic_json(DATA_DIR / "token.json", json.loads(credentials.to_json()))
        finally:
            self.session.close()

    def make_previous_private(self, previous, state):
        """Retire an old version, preserving status fields and a private backup."""
        video_id = previous["video_id"]
        items = self.get("videos", part="snippet,status", id=video_id).get("items", [])
        if len(items) != 1 or items[0].get("snippet", {}).get("channelId") != state.data["channel_id"]:
            raise ToolError("לא ניתן לאמת את הסרטון הקודם בערוץ; הפרטיות לא שונתה.")
        status = items[0]["status"]
        if status.get("privacyStatus") != "private" or status.get("publishAt"):
            previous.setdefault("status_before_private", status)
            state.save()
            # Omitting publishAt cancels a scheduled publication of the old version.
            updated = {key: status[key] for key in ("license", "embeddable", "publicStatsViewable",
                                                    "selfDeclaredMadeForKids", "containsSyntheticMedia")
                       if key in status}
            updated["privacyStatus"] = "private"
            self.request("PUT", "videos", repeat=True, params={"part": "status"},
                         json={"id": video_id, "status": updated})
            items = self.get("videos", part="status", id=video_id).get("items", [])
            if (len(items) != 1 or items[0].get("status", {}).get("privacyStatus") != "private" or
                    items[0].get("status", {}).get("publishAt")):
                raise ToolError("פרטיות הסרטון הקודם טרם אומתה; הטיפול יושלם בהרצה הבאה.")
        previous["made_private_at"] = now()
        state.save()

    def disclose_ai(self, video, channel_id):
        if video.get("snippet", {}).get("channelId") != channel_id:
            raise ToolError("הסרטון אינו שייך לערוץ שהוגדר; סימון AI לא שונה.")
        status = video["status"]
        updated = {key: status[key] for key in ("privacyStatus", "publishAt", "license", "embeddable",
                                                "publicStatsViewable", "selfDeclaredMadeForKids") if key in status}
        updated["containsSyntheticMedia"] = True
        result = self.request("PUT", "videos", repeat=True, params={"part": "status"},
                              json={"id": video["id"], "status": updated}).json()
        # YouTube echoes this field on writes; videos.list may omit it.
        if result.get("status", {}).get("containsSyntheticMedia") is not True:
            raise ToolError("YouTube לא אישר את סימון ה-AI; נדרשת בדיקה לפני המשך.")
        return result

    def request(self, method, endpoint, *, repeat=False, accepted=(), **kwargs):
        import requests

        url = endpoint if endpoint.startswith("https://") else BASE + endpoint
        for attempt in range(RETRIES + 1):
            try:
                response = self.session.request(method, url, timeout=(15, 120),
                                                allow_redirects=False, **kwargs)
            except requests.RequestException:
                error = Retryable()
            else:
                if response.status_code in accepted or 200 <= response.status_code < 300:
                    return response
                try:
                    reasons = {item.get("reason") for item in response.json().get("error", {}).get("errors", [])}
                except (ValueError, AttributeError, TypeError):
                    reasons = set()
                if reasons & QUOTA_REASONS or response.status_code == 429:
                    reason = ", ".join(sorted(reasons & QUOTA_REASONS)) or "rateLimit"
                    raise QuotaError(f"מכסת YouTube או מגבלת קצב מוצתה ({reason}, HTTP {response.status_code}); הריצה נעצרה ללא ניסיונות נוספים.")
                if response.status_code in {500, 502, 503, 504}:
                    error = Retryable(retry_after(response))
                else:
                    reason = next(iter(sorted(reasons & SAFE_REASONS)), "apiError")
                    raise Rejected(f"YouTube דחה בקשה (HTTP {response.status_code}, {reason}); פרטי התגובה הוסתרו.")
            # POSTs are never blindly retried: their outcome could be uncertain.
            if not repeat or attempt == RETRIES:
                raise error
            pause(attempt, error.retry_after)

    def get(self, endpoint, **params):
        return self.request("GET", endpoint, repeat=True, params=params).json()

    def pages(self, endpoint, **params):
        while True:
            page = self.get(endpoint, **params)
            yield from page.get("items", [])
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]

    def check_channel(self, expected):
        channels = self.get("channels", part="id", mine="true").get("items", [])
        if len(channels) != 1 or channels[0]["id"] != expected:
            raise ToolError("הערוץ המחובר אינו YOUTUBE_CHANNEL_ID שהוגדר; ההעלאה נחסמה.")

    def category(self, region="IL"):
        categories = self.get("videoCategories", part="snippet", regionCode=region).get("items", [])
        assignable = {item["id"] for item in categories if item["snippet"].get("assignable")}
        if "27" in assignable:
            return "27"
        if "22" in assignable:
            print("קטגוריית Education אינה זמינה באזור; תיבחר People & Blogs (22).")
            return "22"
        raise ToolError("אין קטגוריית Education או קטגוריית גיבוי זמינה באזור שהוגדר.")

    def playlist(self, title, state, book):
        if title != book:
            raise ToolError("שם הפלייליסט חייב להיות זהה לשם הספר המלא ב-Neon.")
        matches = [item for item in self.pages("playlists", part="snippet,status", mine="true", maxResults=50)
                   if item["snippet"]["title"] == title]
        if len(matches) > 1:
            raise ToolError("קיימים כמה פלייליסטים בעלי אותו שם; נדרשת בדיקה ידנית.")
        saved = state.data["playlists"].get(book, {})
        if matches:
            found = matches[0]
            if saved.get("id") and found["id"] != saved["id"]:
                raise ToolError("מזהה הפלייליסט השתנה; נדרשת בדיקה ידנית.")
            state.data["playlists"][book] = {"id": found["id"], "status": "ready"}
            state.save()
            return found["id"]
        if saved:
            raise ToolError("פלייליסט קודם לא נמצא או שיצירתו לא ודאית; לא ייווצר פלייליסט נוסף.")
        # Scope was checked at connect(); record intent before the first mutation.
        state.data["playlists"][book] = {"status": "creating"}
        state.save()
        try:
            result = self.request("POST", "playlists", params={"part": "snippet,status"}, json={
                "snippet": {"title": title, "defaultLanguage": "he"},
                "status": {"privacyStatus": "private"}}).json()
        except Rejected:
            # A definitive rejection created nothing. Unknown network/5xx results
            # keep the 'creating' intent and require reconciliation on next run.
            del state.data["playlists"][book]
            state.save()
            raise
        state.data["playlists"][book] = {"id": result["id"], "status": "ready"}
        state.save()
        return result["id"]

    def add_to_playlist(self, playlist_id, entry, state):
        items = self.get("playlistItems", part="id", playlistId=playlist_id,
                         videoId=entry["video_id"], maxResults=50).get("items", [])
        if not items:
            if entry.get("playlist_insert_attempted"):
                raise ToolError("הוספה קודמת לפלייליסט לא ודאית; נדרשת בדיקה ידנית לפני ניסיון נוסף.")
            entry["playlist_insert_attempted"] = True
            state.save()
            try:
                self.request("POST", "playlistItems", params={"part": "snippet"}, json={"snippet": {
                    "playlistId": playlist_id,
                    "resourceId": {"kind": "youtube#video", "videoId": entry["video_id"]}}})
            except Rejected:
                entry["playlist_insert_attempted"] = False
                state.save()
                raise
        entry.update(playlist_added=True, status="uploaded", playlist_id=playlist_id)
        state.save()

    def upload(self, row, entry, state):
        if is_cloud_only(row.path):
            raise ToolError(f"{row.path.name}: הקובץ נמצא בענן בלבד; דולג ללא הורדה.")
        total = entry["fingerprint"]["size"]
        signature = entry.get("file_signature") or file_signature(row.path.stat())
        if file_signature(row.path.stat()) != signature or row.path.stat().st_size != total:
            raise ToolError("קובץ הסרטון השתנה מאז הבדיקה; ההעלאה נחסמה.")
        mime = mimetypes.guess_type(row.path.name)[0] or "application/octet-stream"
        if not mime.startswith("video/"):
            mime = "application/octet-stream"
        if not entry.get("session_url"):
            if entry.get("status") != "prepared":
                raise ToolError("מצב התחלת ההעלאה לא ודאי; אין להתחיל העלאה נוספת.")
            entry["status"] = "initiating"
            state.save()
            try:
                response = self.request("POST", UPLOAD, params={"uploadType": "resumable", "part": "snippet,status"},
                                        headers={"X-Upload-Content-Length": str(total),
                                                 "X-Upload-Content-Type": mime}, json=row.body)
            except Rejected:
                entry["status"] = "prepared"
                state.save()
                raise
            entry.update(session_url=valid_session(response.headers["Location"]), status="uploading")
            state.save()
        session = valid_session(entry["session_url"])
        offset, failures, probe = 0, 0, True
        if is_cloud_only(row.path):
            raise ToolError(f"{row.path.name}: הקובץ נמצא בענן בלבד; דולג ללא הורדה.")
        with row.path.open("rb") as stream:
            while True:
                if file_signature(os.fstat(stream.fileno())) != signature:
                    raise ToolError("קובץ הסרטון השתנה בזמן ההעלאה; נשמר מצב לבדיקה.")
                try:
                    if probe:
                        response = self.request("PUT", session, repeat=True, accepted=(308, 404, 410), data=b"",
                                                headers={"Content-Range": f"bytes */{total}", "Content-Length": "0"})
                    else:
                        stream.seek(offset)
                        chunk = stream.read(min(CHUNK, total - offset))
                        if not chunk:
                            raise ToolError("לא ניתן לקרוא את המשך הסרטון; נדרשת בדיקה ידנית.")
                        if file_signature(os.fstat(stream.fileno())) != signature:
                            raise ToolError("קובץ הסרטון השתנה בזמן קריאתו; ההעלאה נעצרה.")
                        response = self.request("PUT", session, accepted=(308, 404, 410), data=chunk,
                                                headers={"Content-Type": mime, "Content-Length": str(len(chunk)),
                                                         "Content-Range": f"bytes {offset}-{offset + len(chunk) - 1}/{total}"})
                except Retryable as error:
                    if failures >= RETRIES:
                        raise
                    pause(failures, error.retry_after)
                    failures += 1
                    probe = True  # Ask server, never assume an interrupted chunk was lost.
                    continue
                if response.status_code in {404, 410}:
                    entry["status"] = "needs_review"
                    state.save()
                    raise ToolError("סשן ההעלאה פג; בדקו ב-YouTube לפני החלטה על העלאה חדשה.")
                if response.status_code in {200, 201}:
                    result = response.json()
                    video_id = result.get("id")
                    if not video_id:
                        raise ToolError("YouTube החזיר תשובת השלמה ללא מזהה; נדרשת בדיקה ידנית.")
                    # Persist video ID before any playlist operation; this closes the
                    # reupload window even when adding to the playlist fails.
                    entry.update(video_id=video_id, video_url="https://www.youtube.com/watch?v=" + video_id,
                                 status="playlist_pending", uploaded_at=now(), bytes_uploaded=total)
                    state.save()
                    return
                received = response.headers.get("Range", "")
                match = re.fullmatch(r"bytes=0-([0-9]+)", received) if received else None
                if received and not match:
                    raise ToolError("YouTube החזיר טווח בתים לא תקין; ההעלאה נעצרה.")
                next_offset = int(match[1]) + 1 if match else 0
                if next_offset < offset or next_offset >= total:
                    raise ToolError("טווח ההעלאה אינו תואם לקובץ; נדרשת בדיקה ידנית.")
                if next_offset == offset and not probe:
                    failures += 1
                    if failures > RETRIES:
                        raise ToolError("ההעלאה אינה מתקדמת; נשמר מצב להמשך.")
                    pause(failures, retry_after(response))
                elif next_offset > offset:
                    failures = 0
                offset = next_offset
                entry["bytes_uploaded"] = offset
                state.save()
                if retry_after(response) > 0:
                    pause(0, retry_after(response))
                probe = False
