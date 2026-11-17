"""
generate_embeddings_db.py — שלב 6: יצירת וקטורי embedding ב-DB

מותאם לסכמת Prisma שלך: שמות טבלאות snake_case, FK columns מצוטטים,
IDים TEXT/UUID. מוצא את כל הסיפורים שאין להם וקטור (או שהוקטור נוצר במודל
ישן), בונה searchText מהדאטה המצורף ב-DB, שולח ל-OpenAI ומעדכן 3 עמודות:
    "searchText"      — הטקסט שהוטמע (audit trail)
    embedding         — הוקטור עצמו (vector(1536))
    "embeddingModel"  — שם המודל

idempotent: הרצה שניה לא תקרא ל-API לסיפורים שכבר עודכנו עם אותו מודל.

תלויות:
    pip install psycopg2-binary openai pgvector

משתני סביבה (קוראים גם מ-.env):
    DATABASE_URL=postgresql://...
    OPENAI_API_KEY=sk-...

הערה: דורש שהמיגרציה story-search/migrations/pgvector_migration.sql רצה (תוסף vector מופעל,
שדות embedding/searchText/embeddingModel קיימים).
"""

from __future__ import annotations

import os
import random
import sys
import time
from pathlib import Path
from typing import Any

import psycopg2
from pgvector.psycopg2 import register_vector

# ---- config ----
EMBEDDING_MODEL = "text-embedding-3-small"
DIM             = 1536          # 3-small=1536, 3-large=3072
BATCH_SIZE      = 50
MAX_CHARS       = 20_000   # ~8000 טוקנים בעברית; חוסם חריגה מהמגבלה של OpenAI

MAX_RETRIES         = 5
INITIAL_BACKOFF     = 2.0
SLEEP_BETWEEN_CALLS = 0.05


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


# ---- search text builder ----
def _rep(text: str, n: int) -> str:
    return " ".join([text] * n) if text else ""


def build_search_text(row: dict[str, Any]) -> str:
    """
    Weights (by repetition):
      ×3  title, conceptsFromIndex, keywordsFromIndex, topicName
      ×2  summaryAi, shortAnswer, expansion, shu_refs, shas_refs
      ×1  conceptsAi, keywordsAi, legalQuestion
    """
    title        = (row.get("title") or "").strip()
    legal_q      = (row.get("legalQuestion") or "").strip()
    summary      = (row.get("summaryAi") or "").strip()
    short_answer = (row.get("shortAnswer") or "").strip()
    expansion    = (row.get("expansion") or "").strip()
    concepts     = " ".join(row.get("conceptsAi") or [])
    concepts_idx = " ".join(row.get("conceptsFromIndex") or [])
    keywords     = " ".join(row.get("keywordsAi") or [])
    keywords_idx = " ".join(row.get("keywordsFromIndex") or [])
    topic_name   = (row.get("topicName") or "").strip()

    shu_parts: list[str] = []
    for r in row.get("shu_refs", []):
        section = (r.get("section") or "").strip()
        siman   = r.get("siman", "")
        title_s = (r.get("title") or "").strip()
        seif    = r.get("seif", "")
        chunk   = f"{section} סימן {siman} סעיף {seif}"
        if title_s:
            chunk += f" {title_s}"
        shu_parts.append(chunk.strip())
    shu_text = " | ".join(shu_parts)

    shas_parts: list[str] = []
    for r in row.get("shas_refs", []):
        masechet = (r.get("masechet") or "").strip()
        daf      = r.get("daf", "")
        amud     = (r.get("amud") or "").strip()
        source   = (r.get("sourceText") or "").strip()
        chunk    = f"{masechet} דף {daf} עמוד {amud}"
        if source:
            chunk += f" {source}"
        shas_parts.append(chunk.strip())
    shas_text = " | ".join(shas_parts)

    parts = [
        _rep(title,        3),
        _rep(concepts_idx, 3),
        _rep(keywords_idx, 3),
        _rep(topic_name,   3),
        _rep(summary,      2),
        _rep(short_answer, 2),
        _rep(expansion,    1),
        _rep(shu_text,     2),
        _rep(shas_text,    2),
        _rep(concepts,     1),
        _rep(keywords,     1),
        _rep(legal_q,      1),
    ]
    return " ".join(p for p in parts if p)[:MAX_CHARS]


# ---- DB queries ----
def fetch_pending(cur) -> list[dict[str, Any]]:
    """שורות שדורשות embedding (ריק או מודל אחר)."""
    cur.execute(
        """
        SELECT
            s.id,
            s."bookId",
            s."storyOrder",
            s."title",
            s."legalQuestion",
            s."summaryAi",
            s."shortAnswer",
            s."expansion",
            s."conceptsAi",
            s."conceptsFromIndex",
            s."keywordsAi",
            s."keywordsFromIndex",
            t."name" AS topic_name
        FROM stories s
        LEFT JOIN topics t ON s."topicId" = t.id
        WHERE s.embedding IS NULL
           OR s."embeddingModel" IS DISTINCT FROM %s
        ORDER BY s."bookId", s."storyOrder"
        """,
        (EMBEDDING_MODEL,),
    )
    return [
        {
            "id":                r[0],
            "bookId":            r[1],
            "storyOrder":        r[2],
            "title":             r[3],
            "legalQuestion":     r[4],
            "summaryAi":         r[5],
            "shortAnswer":       r[6],
            "expansion":         r[7],
            "conceptsAi":        r[8]  or [],
            "conceptsFromIndex": r[9]  or [],
            "keywordsAi":        r[10] or [],
            "keywordsFromIndex": r[11] or [],
            "topicName":         r[12],
        }
        for r in cur.fetchall()
    ]


def fetch_relations(cur, story_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """אזכורי שו"ע + ש"ס לסיפור בודד."""
    cur.execute(
        """
        SELECT sec."name", sim."siman", sim."title", ss."seif"
        FROM story_to_shu ss
        JOIN shu_simanim   sim ON ss."shuSimanId" = sim.id
        JOIN shu_sections  sec ON sim."sectionId" = sec.id
        WHERE ss."storyId" = %s
        ORDER BY sec."name", sim."siman", ss."seif"
        """,
        (story_id,),
    )
    shu = [{"section": r[0], "siman": r[1], "title": r[2], "seif": r[3]}
           for r in cur.fetchall()]

    cur.execute(
        """
        SELECT m."name", p."daf", p."amud", ss."sourceText"
        FROM story_to_shas ss
        JOIN shas_pages p ON ss."shasPageId" = p.id
        JOIN masechtot  m ON p."masechetId"  = m.id
        WHERE ss."storyId" = %s
        ORDER BY m."name", p."daf", p."amud"
        """,
        (story_id,),
    )
    shas = [{"masechet": r[0], "daf": r[1], "amud": r[2], "sourceText": r[3]}
            for r in cur.fetchall()]

    return shu, shas


def update_embedding(cur, story_id: str, search_text: str,
                     vector: list[float], model: str) -> None:
    cur.execute(
        """
        UPDATE stories
        SET "searchText"     = %s,
            embedding        = %s,
            "embeddingModel" = %s,
            "updatedAt"      = NOW()
        WHERE id = %s
        """,
        (search_text, vector, model, story_id),
    )


# ---- OpenAI ----
def embed_with_retry(text: str) -> list[float]:
    from openai import OpenAI
    client = OpenAI()
    last: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            resp = client.embeddings.create(model=EMBEDDING_MODEL, input=text)
            vec = list(resp.data[0].embedding)
            if len(vec) != DIM:
                raise ValueError(f"unexpected dim {len(vec)} (want {DIM})")
            return vec
        except Exception as e:
            last = e
            wait = INITIAL_BACKOFF * (2 ** attempt) + random.uniform(0, 1)
            time.sleep(wait)
    raise RuntimeError(f"embed failed after {MAX_RETRIES} retries: {last}")


# ---- main ----
def main() -> int:
    load_dotenv()

    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    if not os.environ.get("OPENAI_API_KEY"):
        print("ERROR: OPENAI_API_KEY not set", file=sys.stderr)
        return 1

    conn = psycopg2.connect(db_url)
    register_vector(conn)            # מאפשר list[float] → vector(1536)
    cur = conn.cursor()

    try:
        pending = fetch_pending(cur)
        if not pending:
            print("Nothing to do — all stories already have current embedding.")
            return 0
        print(f"Found {len(pending)} stories pending embedding (model={EMBEDDING_MODEL})")

        ok = failed = 0
        for i, row in enumerate(pending, 1):
            try:
                shu, shas = fetch_relations(cur, row["id"])
                row["shu_refs"]  = shu
                row["shas_refs"] = shas

                text = build_search_text(row)
                if not text.strip():
                    raise ValueError("empty search text")

                vec = embed_with_retry(text)
                update_embedding(cur, row["id"], text, vec, EMBEDDING_MODEL)

                ok += 1
                if ok % BATCH_SIZE == 0:
                    conn.commit()
                print(f"[{i}/{len(pending)}] {row['bookId']}-{row['storyOrder']} "
                      f"id={row['id'][:8]}.. ok ({len(text)} chars)")

                time.sleep(SLEEP_BETWEEN_CALLS)
            except Exception as e:
                conn.rollback()
                failed += 1
                print(f"[{i}/{len(pending)}] id={row['id'][:8]}.. FAILED: {e}",
                      file=sys.stderr)

        conn.commit()
        print(f"\nDone. ok={ok} failed={failed}")
        return 0 if failed == 0 else 2
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
