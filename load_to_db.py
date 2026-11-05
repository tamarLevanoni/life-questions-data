"""
load_to_db.py — שלב 3: db_seed.json → Postgres

מותאם לסכמת Prisma:
- שמות טבלאות snake_case (books, stories, topics, shu_sections, shu_simanim,
  masechtot, shas_pages, story_to_shu, story_to_shas)
- IDים TEXT/UUID — נוצרים ב-Python לפני INSERT (Prisma's @default(uuid()) הוא
  client-side; ב-DB אין DEFAULT, אז חובה לספק ערך)
- שדות camelCase מצוטטים ב-SQL ("bookId" וכו')
- updatedAt מסופק ב-NOW() ל-stories

idempotent: ON CONFLICT על המפתחות הייחודיים → upsert.

תלויות:
    pip install psycopg2-binary

משתני סביבה (קוראים גם מ-.env):
    DATABASE_URL=postgresql://user:pass@host:port/dbname
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import psycopg2

DB_SEED = "db_seed.json"


def new_id() -> str:
    return str(uuid.uuid4())


# ---- env ----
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


# ---- per-table loaders ----
def upsert_books(cur, items: list[dict[str, Any]]) -> dict[str, str]:
    """Returns {book_name: uuid}."""
    ids: dict[str, str] = {}

    for b in items:
        cur.execute(
            """
            INSERT INTO books (id, "name", "orderIndex")
            VALUES (%s, %s, %s)
            ON CONFLICT ("name") DO UPDATE
            SET "orderIndex" = EXCLUDED."orderIndex"
            RETURNING id
            """,
            (new_id(), b["name"], b["orderIndex"]),
        )
        ids[b["name"]] = cur.fetchone()[0]

    return ids


def upsert_topics(cur, items: list[dict[str, Any]],
                  book_ids: dict[str, str]) -> dict[tuple[str, str], str]:
    """Returns {(book_name, topic_name): uuid}."""
    ids: dict[tuple[str, str], str] = {}
    for t in items:
        book_id = book_ids[t["bookName"]]
        cur.execute(
            """
            INSERT INTO topics (id, "bookId", "name", "orderIndex")
            VALUES (%s, %s, %s, %s)
            ON CONFLICT ("bookId", "name")
            DO UPDATE SET "orderIndex" = EXCLUDED."orderIndex"
            RETURNING id
            """,
            (new_id(), book_id, t["name"], t["orderIndex"]),
        )
        ids[(t["bookName"], t["name"])] = cur.fetchone()[0]
    return ids


def upsert_shu_sections(cur, items: list[dict[str, Any]]) -> dict[str, str]:
    ids: dict[str, str] = {}
    for s in items:
        cur.execute(
            """
            INSERT INTO shu_sections (id, "name") VALUES (%s, %s)
            ON CONFLICT ("name") DO UPDATE SET "name" = EXCLUDED."name"
            RETURNING id
            """,
            (new_id(), s["name"]),
        )
        ids[s["name"]] = cur.fetchone()[0]
    return ids


def upsert_shu_simanim(cur, items: list[dict[str, Any]],
                       section_ids: dict[str, str]) -> dict[tuple[str, int], str]:
    ids: dict[tuple[str, int], str] = {}
    for s in items:
        cur.execute(
            """
            INSERT INTO shu_simanim (id, "sectionId", "siman", "title")
            VALUES (%s, %s, %s, %s)
            ON CONFLICT ("sectionId", "siman")
            DO UPDATE SET "title" = COALESCE(EXCLUDED."title", shu_simanim."title")
            RETURNING id
            """,
            (new_id(), section_ids[s["sectionName"]], s["siman"], s["title"]),
        )
        ids[(s["sectionName"], s["siman"])] = cur.fetchone()[0]
    return ids


def upsert_masechtot(cur, items: list[dict[str, Any]]) -> dict[str, str]:
    ids: dict[str, str] = {}
    for m in items:
        cur.execute(
            """
            INSERT INTO masechtot (id, "name", "orderIndex")
            VALUES (%s, %s, %s)
            ON CONFLICT ("name") DO UPDATE SET "orderIndex" = EXCLUDED."orderIndex"
            RETURNING id
            """,
            (new_id(), m["name"], m["orderIndex"]),
        )
        ids[m["name"]] = cur.fetchone()[0]
    return ids


def upsert_shas_pages(cur, items: list[dict[str, Any]],
                      masechet_ids: dict[str, str]) -> dict[tuple[str, int, str], str]:
    ids: dict[tuple[str, int, str], str] = {}
    for p in items:
        cur.execute(
            """
            INSERT INTO shas_pages (id, "masechetId", "daf", "amud")
            VALUES (%s, %s, %s, %s)
            ON CONFLICT ("masechetId", "daf", "amud")
            DO UPDATE SET "amud" = EXCLUDED."amud"
            RETURNING id
            """,
            (new_id(), masechet_ids[p["masechetName"]], p["daf"], p["amud"]),
        )
        ids[(p["masechetName"], p["daf"], p["amud"])] = cur.fetchone()[0]
    return ids


def upsert_stories(cur, items: list[dict[str, Any]],
                   book_ids: dict[str, str],
                   topic_ids: dict[tuple[str, str], str],
                   siman_ids: dict[tuple[str, int], str]) -> dict[tuple[str, int], str]:
    """
    שדות AI/embedding לא מטופלים כאן — נשארים NULL וימולאו ע"י
    generate_embeddings_db.py.
    """
    ids: dict[tuple[str, int], str] = {}
    for s in items:
        book_id  = book_ids[s["bookName"]]
        topic_id = topic_ids.get((s["bookName"], s["topicName"]))
        if topic_id is None:
            raise ValueError(
                f"Story {s['bookName']!r}-{s['storyOrder']}: "
                f"topic {s['topicName']!r} not found"
            )
        central = s.get("centralShu")
        central_siman_id = siman_ids.get((central["sectionName"], central["siman"])) if central else None
        cur.execute(
            """
            INSERT INTO stories (
                id,
                "bookId", "storyOrder", "topicId",
                "title", "storyBody",
                "legalQuestion", "legalQuestionSource", "shortAnswer", "expansion",
                "sourceReferencesText", "summaryAi",
                "conceptsAi", "keywordsAi", "conceptsFromIndex", "keywordsFromIndex",
                "videoUrl", "imageUrl",
                "centralShuSimanId",
                "updatedAt"
            )
            VALUES (
                %s,
                %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s,
                %s, %s,
                %s,
                NOW()
            )
            ON CONFLICT ("bookId", "storyOrder")
            DO UPDATE SET
                "topicId"              = EXCLUDED."topicId",
                "title"                = EXCLUDED."title",
                "storyBody"            = EXCLUDED."storyBody",
                "legalQuestion"        = EXCLUDED."legalQuestion",
                "legalQuestionSource"  = EXCLUDED."legalQuestionSource",
                "shortAnswer"          = EXCLUDED."shortAnswer",
                "expansion"            = EXCLUDED."expansion",
                "sourceReferencesText" = EXCLUDED."sourceReferencesText",
                "summaryAi"            = EXCLUDED."summaryAi",
                "conceptsAi"           = EXCLUDED."conceptsAi",
                "keywordsAi"           = EXCLUDED."keywordsAi",
                "conceptsFromIndex"    = EXCLUDED."conceptsFromIndex",
                "keywordsFromIndex"    = EXCLUDED."keywordsFromIndex",
                "videoUrl"             = EXCLUDED."videoUrl",
                "imageUrl"             = EXCLUDED."imageUrl",
                "centralShuSimanId"    = EXCLUDED."centralShuSimanId",
                "updatedAt"            = NOW()
            RETURNING id
            """,
            (
                new_id(),
                book_id, s["storyOrder"], topic_id,
                s["title"], s["storyBody"],
                s["legalQuestion"], s["legalQuestionSource"], s["shortAnswer"], s["expansion"],
                s["sourceReferencesText"], s["summaryAi"],
                s["conceptsAi"], s["keywordsAi"], s["conceptsFromIndex"], s["keywordsFromIndex"],
                s["videoUrl"], s["imageUrl"],
                central_siman_id,
            ),
        )
        ids[(s["bookName"], s["storyOrder"])] = cur.fetchone()[0]
    return ids


def upsert_story_to_shu(cur, items: list[dict[str, Any]],
                        story_ids: dict[tuple[str, int], str],
                        siman_ids: dict[tuple[str, int], str]) -> int:
    n = 0
    for r in items:
        cur.execute(
            """
            INSERT INTO story_to_shu ("storyId", "shuSimanId", "seif")
            VALUES (%s, %s, %s)
            ON CONFLICT ("storyId", "shuSimanId", "seif") DO NOTHING
            """,
            (
                story_ids[(r["bookName"], r["storyOrder"])],
                siman_ids[(r["sectionName"], r["siman"])],
                r["seif"],
            ),
        )
        n += 1
    return n


def upsert_story_to_shas(cur, items: list[dict[str, Any]],
                         story_ids: dict[tuple[str, int], str],
                         page_ids: dict[tuple[str, int, str], str]) -> int:
    n = 0
    for r in items:
        cur.execute(
            """
            INSERT INTO story_to_shas ("storyId", "shasPageId", "sourceText")
            VALUES (%s, %s, %s)
            ON CONFLICT ("storyId", "shasPageId")
            DO UPDATE SET "sourceText" = EXCLUDED."sourceText"
            """,
            (
                story_ids[(r["bookName"], r["storyOrder"])],
                page_ids[(r["masechetName"], r["daf"], r["amud"])],
                r["sourceText"],
            ),
        )
        n += 1
    return n


# ---- main ----
def main(argv: list[str]) -> int:
    load_dotenv()

    seed_path = Path(argv[1]) if len(argv) > 1 else Path(DB_SEED)
    if not seed_path.exists():
        print(f"ERROR: seed file not found: {seed_path}", file=sys.stderr)
        return 1

    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set (use .env)", file=sys.stderr)
        return 1

    seed = json.loads(seed_path.read_text(encoding="utf-8"))

    conn = psycopg2.connect(db_url)
    conn.autocommit = False
    cur = conn.cursor()

    try:
        book_ids     = upsert_books(cur, seed["books"])
        topic_ids    = upsert_topics(cur, seed["topics"], book_ids)
        section_ids  = upsert_shu_sections(cur, seed["shu_sections"])
        siman_ids    = upsert_shu_simanim(cur, seed["shu_simanim"], section_ids)
        masechet_ids = upsert_masechtot(cur, seed["masechtot"])
        page_ids     = upsert_shas_pages(cur, seed["shas_pages"], masechet_ids)
        story_ids    = upsert_stories(cur, seed["stories"], book_ids, topic_ids, siman_ids)
        s2shu_n      = upsert_story_to_shu(cur, seed["story_to_shu"], story_ids, siman_ids)
        s2shas_n     = upsert_story_to_shas(cur, seed["story_to_shas"], story_ids, page_ids)

        conn.commit()

        print()
        print("Loaded successfully:")
        print(f"  books:         {len(book_ids)}")
        print(f"  topics:        {len(topic_ids)}")
        print(f"  shu_sections:  {len(section_ids)}")
        print(f"  shu_simanim:   {len(siman_ids)}")
        print(f"  masechtot:     {len(masechet_ids)}")
        print(f"  shas_pages:    {len(page_ids)}")
        print(f"  stories:       {len(story_ids)}  (embedding=NULL → run generate_embeddings_db.py)")
        print(f"  story_to_shu:  {s2shu_n}")
        print(f"  story_to_shas: {s2shas_n}")
        return 0
    except Exception as e:
        conn.rollback()
        print(f"\nERROR (rolled back): {e}", file=sys.stderr)
        return 2
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
