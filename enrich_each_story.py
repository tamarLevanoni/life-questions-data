"""
enrich_each_story.py
====================
מעשיר סיפורים בשדות AI ומפיק JSONL מוכן 1:1 לטעינה ל-DB (סכמת Prisma הקיימת).

עקרונות:
- בקשת AI עצמאית לכל סיפור (ללא קונטקסט בין סיפורים).
- מינימום טוקנים: שולחים ל-AI רק את 6 השדות שהוא חייב לקרוא; כל המטא-דאטה
  (book.name, storyOrder, topic, shu, shas, embedding, video/image) עוברת בקוד.
- legalQuestionSource נקבע בקוד (לא ע"י המודל).
- אם legalQuestion כבר קיים — ה-AI לא מתבקש להחזיר אותו, רק summaryAi+conceptsAi.

קבצים:
  קלט   : ai_enrichment_input.jsonl   — שורה אחת לסיפור (מבנה {story, shu, shas} כמו בדוגמה)
  פלט   : ai_enriched_output.jsonl    — אותו מבנה, עם השדות החדשים, מוכן ל-DB
  מטמון : ai_cache.json               — לפי "book.name-storyOrder"
  שגיאות: ai_errors.jsonl              — סיפורים שנכשלו (ללא עצירת הריצה)

ספק ברירת מחדל: Anthropic claude-haiku-4-5.
החלפה ל-OpenAI: שנו את PROVIDER ל-"openai" ו-MODEL ל-"gpt-4o-mini".

תלויות:
  pip install anthropic   (אם PROVIDER=anthropic)
  pip install openai      (אם PROVIDER=openai)

משתני סביבה (קוראים גם מ-.env):
  ANTHROPIC_API_KEY  או  OPENAI_API_KEY
"""

from __future__ import annotations

import json
import os
import random
import time
from pathlib import Path
from typing import Any

# ---------------- config ----------------
INPUT_FILE   = "ai_enrichment_input.jsonl"
OUTPUT_FILE  = "ai_enriched_output.jsonl"
CACHE_FILE   = "ai_cache.json"
ERRORS_FILE  = "ai_errors.jsonl"

PROVIDER = "openai"
MODEL = "gpt-5.4-mini"
TEMPERATURE = 0.1
MAX_TOKENS = 500

MAX_RETRIES        = 5
INITIAL_BACKOFF    = 2.0
SLEEP_BETWEEN_CALLS = 0.3      # rate-limit עדין

# חתוך גוף-סיפור ארוך לחיסכון נוסף בטוקנים. None = ללא הגבלה.
STORY_BODY_LIMIT: int | None = None

SYSTEM_PROMPT = (
    "אתה מעבד סיפורים הלכתיים לצורך חיפוש סמנטי ויצירת embeddings בלבד. "
    "החזר JSON תקין בלבד, ללא טקסט נוסף וללא code fences. "
    "כתוב בעברית תקינה. "
    "אל תמציא עובדות, מקורות, שמות, פרטי מקרה או מסקנות שאינן בקלט. "
    "אל תפסוק מעבר למה שנאמר בתשובה ובהרחבה. "
    "אם יש ספק — נסח בזהירות או השמט."
)

# כש-legalQuestion קיים — מבקשים רק 3 שדות (חיסכון בטוקני פלט)
USER_PROMPT_WITH_LQ = """לפניך סיפור הלכתי. החזר JSON עם השדות:
{{ "summaryAi": string, "conceptsAi": [string], "keywordsAi": [string] }}

הנחיות:
- summaryAi מיועד לחיפוש סמנטי ול־embeddings בלבד, לא לתצוגה למשתמש.
- כתוב 1–2 משפטים בעברית.
- סכם את הסוגיה ההלכתית והעיקרון ההלכתי, לא את העלילה.
- התבסס בעיקר על legalQuestion + shortAnswer + expansion.
- כלול את תוצאת הדין רק כפי שהיא מופיעה בקלט: חייב / פטור / אסור / מותר / מחלוקת / תלוי בתנאי.
- אם הדין תלוי בתנאים, במחלוקת, במנהגי פסיקה או בספק — ציין זאת בקיצור.
- שלב מונחים הלכתיים טבעיים רק כשהם באמת עולים מהקלט.
- מותר להשתמש במילים נרדפות הלכתיות מועילות לחיפוש, אך רק אם הן נאמנות לתוכן.
- אל תוסיף מקורות.
- אל תוסיף פרטי סיפור חדשים.
- אל תכתוב ניסוח דרשני, שיווקי או ספרותי.
- אל תכריע מעבר למה שנכתב בקלט.
- השתמש בעברית תקינה.
- אל תשתמש בשמות הדמויות גם אם הם מופיעים בקלט.
- כתוב תמיד בלשון כללית: אדם, מזיק, ניזק, בעל החפץ, בעל הבהמה, בעל החצר, שומר, מציל.
- אם הפלט כולל שם פרטי ב-summaryAi — הפלט פסול.
- אל תכתוב ביטויים טכניים כמו "לפי הקלט", "בסיפור", "במקרה המתואר"; נסח את הסיכום כאמירה הלכתית כללית.

- conceptsAi: עד 5 מונחים הלכתיים קצרים — 2-3 מילים לכל היותר.
  דוגמאות טובות: "נזקי אש", "ריבוי משא", "אש שלא ברשות", "חיוב מזיק", "גרמא בנזיקין".
  דוגמאות רעות: "השגחה ראויה על אש דלוקה", "הערכה אובייקטיבית של נזק" (ארוכים מדי).
  ללא הסברים, ללא כפילויות, ללא מקורות, ללא מילות עלילה רגילות.
  העדף מושגים הלכתיים מדויקים על פני מילים כלליות.
  - השתמש בעברית תקינה.



- keywordsAi: עד 5 מילות מפתח עלילתיות/נושאיות (אנשים, חפצים, מצבים, הקשר יומיומי).
  ללא כפילויות, ללא מונחים הלכתיים.
  - השתמש בעברית תקינה.
  - צריכים להיות מילים שהמשתמש באמת עשוי לחפש: חפצים, מקומות, סיטואציות, פעולות.
- דוגמאות טובות: רכב, צמיג, פנצ׳ר, חצר, מחשב נייד, סולם, עין הרע.
- דוגמאות רעות: שלומי, יוני, אורי, דני.
- הימנע ממילים כלליות מדי כמו "חברה", "אדם", "נזק", "תשלום"; העדף מונח ספציפי כמו "חברת שמירה", "שומר", "חפירה", "פקח".


קלט:
{payload}"""

# כש-legalQuestion ריק — מבקשים גם לייצר אותו
USER_PROMPT_NO_LQ = """לפניך סיפור הלכתי שאין בו שאלה הלכתית מוגדרת. החזר JSON עם השדות:
{{ "legalQuestion": string, "legalQuestionSource": "generated", "summaryAi": string, "conceptsAi": [string], "keywordsAi": [string] }}

הנחיות:
- legalQuestion: צור שאלה הלכתית אחת ברורה, משפט אחד קצר ומדויק.
  השאלה חייבת להתבסס רק על פרטי המקרה, shortAnswer וההרחבה.
  אל תוסיף עובדות חדשות.
  אל תנסח שאלה רחבה מדי אם המקרה מצומצם.
  אל תכלול תשובה בתוך השאלה.
  - השתמש בעברית תקינה.
  legalQuestionSource חייב להיות "generated".

- summaryAi מיועד לחיפוש סמנטי ול־embeddings בלבד, לא לתצוגה למשתמש.
- כתוב 1–2 משפטים בעברית.
- סכם את הסוגיה ההלכתית והעיקרון ההלכתי, לא את העלילה.
- התבסס בעיקר על shortAnswer + expansion.
- כלול את תוצאת הדין רק כפי שהיא מופיעה בקלט: חייב / פטור / אסור / מותר / מחלוקת / תלוי בתנאי.
- אם הדין תלוי בתנאים, במחלוקת, במנהגי פסיקה או בספק — ציין זאת בקיצור.
- שלב מונחים הלכתיים טבעיים רק כשהם באמת עולים מהקלט.
- מותר להשתמש במילים נרדפות הלכתיות מועילות לחיפוש, אך רק אם הן נאמנות לתוכן.
- אל תוסיף מקורות.
- אל תוסיף פרטי סיפור חדשים.
- אל תכתוב ניסוח דרשני, שיווקי או ספרותי.
- אל תכריע מעבר למה שנכתב בקלט.
- השתמש בעברית תקינה.
- אל תשתמש בשמות הדמויות גם אם הם מופיעים בקלט.
- כתוב תמיד בלשון כללית: אדם, מזיק, ניזק, בעל החפץ, בעל הבהמה, בעל החצר, שומר, מציל.
- אם הפלט כולל שם פרטי ב-summaryAi — הפלט פסול.
- אל תכתוב ביטויים טכניים כמו "לפי הקלט", "בסיפור", "במקרה המתואר"; נסח את הסיכום כאמירה הלכתית כללית.


- conceptsAi: עד 5 מונחים הלכתיים קצרים — 2-3 מילים לכל היותר.
  דוגמאות טובות: "נזקי אש", "ריבוי משא", "אש שלא ברשות", "חיוב מזיק", "גרמא בנזיקין".
  דוגמאות רעות: "השגחה ראויה על אש דלוקה", "הערכה אובייקטיבית של נזק" (ארוכים מדי).
  ללא הסברים, ללא כפילויות, ללא מקורות, ללא מילות עלילה רגילות.
  העדף מושגים הלכתיים מדויקים על פני מילים כלליות.
  - השתמש בעברית תקינה.


- keywordsAi: עד 5 מילות מפתח עלילתיות/נושאיות (אנשים, חפצים, מצבים, הקשר יומיומי).
  ללא כפילויות, ללא מונחים הלכתיים.
  - אל תכניס שמות פרטיים של דמויות.
  - השתמש בעברית תקינה.
- צריכים להיות מילים שהמשתמש באמת עשוי לחפש: חפצים, מקומות, סיטואציות, פעולות.
- דוגמאות טובות: רכב, צמיג, פנצ׳ר, חצר, מחשב נייד, סולם, עין הרע.
- דוגמאות רעות: שלומי, יוני, אורי, דני.
- הימנע ממילים כלליות מדי כמו "חברה", "אדם", "נזק", "תשלום"; העדף מונח ספציפי כמו "חברת שמירה", "שומר", "חפירה", "פקח".


קלט:
{payload}"""


# ---------------- .env loader (no extra deps) ----------------
def load_dotenv() -> None:
    p = Path(".env")
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


# ---------------- cache ----------------
def load_cache() -> dict[str, Any]:
    p = Path(CACHE_FILE)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_cache(cache: dict[str, Any]) -> None:
    Path(CACHE_FILE).write_text(
        json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def cache_key(rec: dict[str, Any], story: dict[str, Any]) -> str:
    book_name = (rec.get("book") or {}).get("name") or "unknown"
    return f"{book_name}-{story.get('storyOrder')}"


# ---------------- AI payload ----------------
def build_payload(story: dict[str, Any]) -> tuple[str, bool]:
    """מחזיר (json מינימלי ל-AI, has_legal_question)."""
    lq = (story.get("legalQuestion") or "").strip()

    body = story.get("storyBody", "") or ""
    if STORY_BODY_LIMIT and len(body) > STORY_BODY_LIMIT:
        body = body[:STORY_BODY_LIMIT]

    minimal: dict[str, Any] = {
        "title":                story.get("title", ""),
        "storyBody":            body,
        "shortAnswer":          story.get("shortAnswer", "") or "",
        "expansion":            story.get("expansion", "") or "",
        "sourceReferencesText": story.get("sourceReferencesText", "") or "",
    }
    if lq:
        minimal["legalQuestion"] = lq
    return json.dumps(minimal, ensure_ascii=False), bool(lq)


# ---------------- AI calls ----------------
def _openai_call(system: str, user: str) -> dict[str, Any]:
    from openai import OpenAI
    client = OpenAI()
    resp = client.chat.completions.create(
        model=MODEL,
        temperature=TEMPERATURE,
        max_completion_tokens=MAX_TOKENS,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ],
    )
    return json.loads(resp.choices[0].message.content or "{}")


def _anthropic_call(system: str, user: str) -> dict[str, Any]:
    import anthropic
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=MODEL,
        temperature=TEMPERATURE,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[
            {"role": "user", "content": user},
            {"role": "assistant", "content": "{"},  # prefill כדי לכפות JSON
        ],
    )
    text = "{" + (resp.content[0].text if resp.content else "")
    return json.loads(text)


def _mock_call(payload: str, has_lq: bool) -> dict[str, Any]:
    """מדמה תשובת AI ללא קריאה לשרת — לבדיקת זרימת הסקריפט."""
    data = json.loads(payload)
    title = data.get("title", "")
    short = (data.get("shortAnswer", "") or "")[:80]
    out: dict[str, Any] = {
        "summaryAi":  f"[MOCK] תקציר הלכתי על: {title}. {short}".strip(),
        "conceptsAi": ["[MOCK] מושג ראשון", "[MOCK] מושג שני"],
        "keywordsAi": ["[MOCK] מילת מפתח א", "[MOCK] מילת מפתח ב"],
    }
    if not has_lq:
        out["legalQuestion"] = f"[MOCK] שאלה הלכתית סינתטית בנושא {title}?"
    return out


def call_ai(payload: str, has_lq: bool) -> dict[str, Any]:
    template = USER_PROMPT_WITH_LQ if has_lq else USER_PROMPT_NO_LQ
    user = template.format(payload=payload)
    if PROVIDER == "mock":
        return _mock_call(payload, has_lq)
    if PROVIDER == "openai":
        return _openai_call(SYSTEM_PROMPT, user)
    if PROVIDER == "anthropic":
        return _anthropic_call(SYSTEM_PROMPT, user)
    raise ValueError(f"Unknown provider: {PROVIDER}")


def call_ai_with_retry(payload: str, has_lq: bool) -> dict[str, Any]:
    last: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            return call_ai(payload, has_lq)
        except Exception as e:
            last = e
            wait = INITIAL_BACKOFF * (2 ** attempt) + random.uniform(0, 1)
            time.sleep(wait)
    raise RuntimeError(f"AI failed after {MAX_RETRIES} retries: {last}")


# ---------------- merge AI fields back into story ----------------
def merge(story: dict[str, Any], ai: dict[str, Any]) -> dict[str, Any]:
    """ממזג את תוצאת ה-AI לאובייקט הסיפור. הקוד (ולא המודל) שומר את החוקים:
    - legalQuestion: אם היה במקור — נשמר 1:1 + source=original. אחרת מהמודל + source=ai_generated.
    - summaryAi: מהמודל.
    - conceptsAi: dedupe(conceptsManual + AI conceptsAi). conceptsManual מוסר מהפלט.
    """
    out = dict(story)
    original_lq = (story.get("legalQuestion") or "").strip()

    # legalQuestion + legalQuestionSource
    if original_lq:
        out["legalQuestion"] = original_lq
        out["legalQuestionSource"] = "original"
    else:
        new_lq = (ai.get("legalQuestion") or "").strip()
        if not new_lq:
            raise ValueError("AI did not return legalQuestion for an empty input")
        out["legalQuestion"] = new_lq
        out["legalQuestionSource"] = "ai_generated"

    # summaryAi
    summary = (ai.get("summaryAi") or "").strip()
    if not summary:
        raise ValueError("AI returned empty summaryAi")
    out["summaryAi"] = summary

    # conceptsAi — רק מה-AI, ללא מיזוג
    ai_concepts = ai.get("conceptsAi") or []
    if not isinstance(ai_concepts, list):
        raise ValueError("conceptsAi from AI must be a list")
    out["conceptsAi"] = [c.strip() for c in ai_concepts if isinstance(c, str) and c.strip()]

    # keywordsAi — רק מה-AI
    ai_keywords = ai.get("keywordsAi") or []
    if not isinstance(ai_keywords, list):
        raise ValueError("keywordsAi from AI must be a list")
    out["keywordsAi"] = [k.strip() for k in ai_keywords if isinstance(k, str) and k.strip()]

    return out


# ---------------- main ----------------
def main() -> None:
    import sys
    resume = "--resume" in sys.argv

    positional = [a for a in sys.argv[1:] if not a.startswith("-")]
    input_file = positional[0] if positional else INPUT_FILE

    load_dotenv()

    inp = Path(input_file)
    if not inp.exists():
        raise FileNotFoundError(f"Missing input file: {INPUT_FILE}")

    cache = load_cache() if resume else {}

    already: set[str] = set()
    if resume:
        out_path = Path(OUTPUT_FILE)
        if out_path.exists():
            for line in out_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                    story = obj.get("story") if isinstance(obj.get("story"), dict) else obj
                    already.add(cache_key(obj, story))
                except json.JSONDecodeError:
                    pass
        print(f"[resume] דולג על {len(already)} סיפורים שכבר עובדו")

    out_f = open(OUTPUT_FILE, "a" if resume else "w", encoding="utf-8")
    err_f = open(ERRORS_FILE, "a" if resume else "w", encoding="utf-8")

    total = ok = skipped = failed = 0

    try:
        with inp.open("r", encoding="utf-8") as f:
            for line_num, raw in enumerate(f, 1):
                raw = raw.strip()
                if not raw:
                    continue
                total += 1

                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError as e:
                    err_f.write(json.dumps(
                        {"line": line_num, "error": f"bad json: {e}"},
                        ensure_ascii=False,
                    ) + "\n")
                    err_f.flush()
                    failed += 1
                    continue

                story = obj.get("story") if isinstance(obj.get("story"), dict) else obj
                key = cache_key(obj, story)

                if key in already:
                    skipped += 1
                    continue

                try:
                    if key in cache:
                        ai_fields = cache[key]
                    else:
                        payload, has_lq = build_payload(story)
                        ai_fields = call_ai_with_retry(payload, has_lq)
                        cache[key] = ai_fields
                        save_cache(cache)
                        time.sleep(SLEEP_BETWEEN_CALLS)

                    enriched_story = merge(story, ai_fields)

                    # שמור על המבנה המקונן אם היה
                    if "story" in obj and isinstance(obj["story"], dict):
                        out_obj = dict(obj)
                        out_obj["story"] = enriched_story
                    else:
                        out_obj = enriched_story

                    out_f.write(json.dumps(out_obj, ensure_ascii=False) + "\n")
                    out_f.flush()
                    already.add(key)
                    ok += 1
                    print(f"[{line_num}] {key} ok")
                except Exception as e:
                    err_f.write(json.dumps(
                        {"line": line_num, "key": key, "error": str(e), "story": story},
                        ensure_ascii=False,
                    ) + "\n")
                    err_f.flush()
                    failed += 1
                    print(f"[{line_num}] {key} FAILED: {e}")
    finally:
        out_f.close()
        err_f.close()

    print(f"\nDone. total={total} ok={ok} skipped={skipped} failed={failed}")


if __name__ == "__main__":
    main()
