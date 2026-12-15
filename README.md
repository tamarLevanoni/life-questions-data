# Life Questions Data — Pipeline

## העלאת סרטונים ל-YouTube

הפעלה ידנית על כל הספרים, עם שמות קבצים מספריים כמו `25.mp4`:

רק סרטונים שזמינים במחשב נבדקים להעלאה; קבצים שנמצאים בענן בלבד מדולגים בלי הורדה.

```bash
# בדיקה בלבד
.venv/bin/python upload_new_videos.py --dry-run

# העלאת חדשים ועדכון הקישורים ב-Neon
.venv/bin/python upload_new_videos.py --execute --confirm-pilot-reviewed

# העלאת חדשים וגם החלפת קבצים שתוכנם השתנה
.venv/bin/python upload_new_videos.py --execute --confirm-pilot-reviewed --replace-changed
```

להחלפה, שמרי את הקובץ החדש באותו שם. לאחר אימות ההעלאה ועדכון הקישור, הסרטון הקודם הופך לפרטי; גם החדש מועלה כפרטי. היסטוריית הגרסאות נשמרת ב-`.youtube/state.json` — אין למחוק אותו. דגל `--confirm-pilot-reviewed` מאשר ששני סרטוני הניסיון הושלמו ונבדקו.

[הכנת התיקיות, בדיקת החלפות וטיפול בתקלות](README-youtube.md).

## זרימת העבודה הכללית

```
questions_from_life_N.jsonl   (או stories.csv → csv_to_stories.py)
    ↓  שלב 1 — העשרה עם AI
ai_enriched_output.jsonl
    ↓  שלב 2 — נרמול
db_seed.json
    ↓  שלב 3 — טעינה
Postgres (load_to_db.py)
    ↓  שלב 4 — embeddings
אינדקס חיפוש ב־Postgres (story-search/search-index.ts)
```

---

## מבנה קובץ הקלט (JSONL)

כל שורה היא אובייקט עם ארבעה מפתחות:

```jsonc
{
  "book": {
    "name": "שאלות מהחיים 5-דיני נזיקין"
  },

  "story": {
    "storyOrder": 1,

    "topic": {
      "name": "יסודות הלכות נזיקין",
      "orderIndex": 1
    },

    "title": "...",
    "storyBody": "...",
    "legalQuestion": "...",
    "legalQuestionSource": "original", // original / ai_generated
    "shortAnswer": "...",
    "expansion": "...",

    "sourceReferencesText": "...",

    "conceptsFromIndex": ["..."],
    "keywordsFromIndex": ["..."],

    "videoUrl": null,
    "imageUrl": null
  },

  "shu": [
    {
      "section": "חושן משפט",
      "siman": 378,
      "isCentral": true,        // מסמן כסימן המרכזי — יאוחסן ב-centralShuSimanId של הסיפור
      "simanTitle": "אסור להזיק ממון חבירו"
    },
    {
      "section": "חושן משפט",
      "siman": 378,
      "seif": 1
    }
  ],

  "shas": [
    {
      "masechet": "בבא קמא",
      "daf": 2,
      "amud": "א",
      "sourceText": "שמירתן עליך וכשהזיק חב המזיק לשלם"
    }
  ]
}
```

---

## פקודות לפי סדר

### שלב 0 (אופציונלי) — CSV לקלט
```bash
python csv_to_stories.py               # קורא stories.csv (ברירת מחדל)
python csv_to_stories.py other.csv
```
מפיק `ai_enrichment_input.jsonl`. שגיאות נכתבות ל-`csv_parse_errors.jsonl`.

---

### שלב 1 — העשרה עם AI
```bash
source .venv/bin/activate

python enrich_each_story.py potchim_shulchan_shabbat_schema.jsonl
python enrich_each_story.py questions_from_life_8.jsonl --resume   # המשך אחרי קריסה
python enrich_each_story.py            # ברירת מחדל: ai_enrichment_input.jsonl
```

מה ה-AI מייצר לכל סיפור:

| שדה | תיאור |
|-----|--------|
| `summaryAi` | 1–2 משפטים לחיפוש סמנטי |
| `conceptsAi` | עד 5 מונחים הלכתיים קצרים |
| `keywordsAi` | עד 5 מילות מפתח עלילתיות |
| `legalQuestion` | רק אם היה ריק בקלט (`legalQuestionSource: "ai_generated"`) |

שדות `conceptsFromIndex` ו-`keywordsFromIndex` עוברים ישר מהקלט ללא שינוי.

| קובץ | תפקיד |
|------|--------|
| `ai_enriched_output.jsonl` | פלט ראשי |
| `ai_errors.jsonl` | סיפורים שנכשלו (הריצה ממשיכה) |
| `ai_cache.json` | שמירת תשובות — רלוונטי ל-`--resume` בלבד |

**ספק AI** — ברירת מחדל `anthropic` (claude-haiku-4-5). לשינוי ערכי `PROVIDER` ו-`MODEL` בראש הקובץ.

```
ANTHROPIC_API_KEY=...   # או OPENAI_API_KEY=...   (ניתן ב-.env)
```

---

### שלב 2 — נרמול לDB
```bash
python normalize_for_db.py ai_enriched_output.jsonl
```
מפיק `db_seed.json` + `seed_summary.txt`.

---

### שלב 3 — טעינה לPostgres
```bash
python load_to_db.py
```
`DATABASE_URL=postgresql://...` (ב-.env).  
idempotent — ניתן להריץ שוב בבטחה.

---

### שלב 4 — בניית אינדקס החיפוש

אחרי טעינת הקטלוג ל־Postgres, מריצים את כלי האינדוקס עם Bun משורש הפרויקט.
הכלי משתמש ב־`DIRECT_URL` או ב־`DATABASE_URL` של מסד היישום.

```bash
bun install --cwd story-search --frozen-lockfile
bun run story-search/search-index.ts migrate
bun run story-search/search-index.ts backfill
bun run story-search/search-index.ts status
```

`migrate` מקים את טבלאות החיפוש ואת האינדקס המילולי. `backfill` משתמש ב־
`OPENAI_API_KEY` כדי להשלים וקטורים חסרים ומשתמש מחדש בווקטורים שתואמים
לחתימת הטקסט ולמודל. אחרי ייבוא או עריכה של סיפורים, מריצים שוב
`backfill` ו־`status`. לפני הפעלת החיפוש החדש בשרת, מוודאים
ש־`status` מציג `ready: true`.

[חוזה האינדקס](story-search/index-contract.json) צריך להיות זהה לקובץ
`src/modules/stories/search-index-contract.json` ב־`life-questions-server`.
ברירת המחדל שומרת מסמכי `scenario`, `principle` ו־`expansion`.

### כלי יצירת Embeddings לעמודות הישנות

```bash
python generate_embeddings_db.py
```
`DATABASE_URL` + `OPENAI_API_KEY` נדרשים.  
idempotent — מדלג על סיפורים שכבר הוטמעו.  
לאיפוס מלא:
```sql
UPDATE stories SET embedding = NULL;
```

---

### חיפוש סמנטי בעמודות הישנות
```bash
python semantic_search.py "האם חייבים לשלם על נזק תוך כדי משחק?"
python semantic_search.py "אדם שגרם נזק בשגגה" --limit 3
python semantic_search.py   # מצב אינטראקטיבי
```

---

## קובץ .env

צור קובץ `.env` בתיקיית הפרויקט:

```bash
cp .env.example .env   # אם קיים תבנית
# או צור ידנית:
touch .env
```

ערוך אותו:
```bash
nano .env   # או: code .env / vim .env
```

תוכן הקובץ לפי השלבים שבהם אתה משתמש:

```env
# שלב 1 — העשרה עם AI (אחד מהם)
ANTHROPIC_API_KEY=sk-ant-...
OPENAI_API_KEY=sk-...

# שלבים 3-4 — Postgres ו-embeddings
DATABASE_URL=postgresql://user:pass@host:port/dbname
```

---

## סביבה וירטואלית (.venv)

```bash
# יצירה (פעם אחת)
python3 -m venv .venv

# כניסה לסביבה
source .venv/bin/activate

# יציאה מהסביבה
deactivate
```

---

## התקנת תלויות
```bash
pip install anthropic          # שלב 1 עם Anthropic
pip install openai             # שלב 1 עם OpenAI / כלי ההטמעה הישן
pip install psycopg2-binary    # טעינה וכלי החיפוש הישנים
pip install pgvector           # כלי ההטמעה והחיפוש הישנים
```
