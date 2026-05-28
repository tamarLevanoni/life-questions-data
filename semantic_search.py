"""
semantic_search.py — חיפוש סמנטי בסיפורים ההלכתיים

לוקח שאלה בעברית, יוצר לה embedding ב-OpenAI, מבצע חיפוש קוסינוס
ב-Neon (משתמש באינדקס HNSW), ומחזיר את K הסיפורים הקרובים ביותר.

תלויות:
    pip install psycopg2-binary openai pgvector

משתני סביבה (קוראים גם מ-.env):
    DATABASE_URL=postgresql://...
    OPENAI_API_KEY=sk-...

שימוש:
    python3 semantic_search.py "האם חייבים לשלם על נזק תוך כדי משחק?"
    python3 semantic_search.py "אדם שגרם נזק בשגגה" --limit 3
    python3 semantic_search.py    # מצב אינטראקטיבי

המודל לחיפוש חייב להיות זהה למודל שעם נוצרו ה-embeddings (כברירת מחדל
text-embedding-3-small). אחרת התוצאות לא ידויקו.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg2
from pgvector.psycopg2 import register_vector

EMBEDDING_MODEL = "text-embedding-3-small"
DEFAULT_LIMIT   = 5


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


def embed_query(query: str) -> list[float]:
    from openai import OpenAI
    client = OpenAI()
    resp = client.embeddings.create(model=EMBEDDING_MODEL, input=query)
    return list(resp.data[0].embedding)


def search(cur, query_vec: list[float], limit: int) -> list[dict]:
    """ORDER BY embedding <=> $1 — cosine distance. נמוך יותר = קרוב יותר.
    cast ל-::vector מפורש כי באופרטור הזה psycopg2 לא יודע את טיפוס הצד השני."""
    # נשלח את הוקטור כליטרל מחרוזת בפורמט שpgvector מצפה לו: '[v1,v2,...]'
    vec_literal = "[" + ",".join(repr(float(x)) for x in query_vec) + "]"
    cur.execute(
        """
        SELECT
            s.id,
            s."bookId",
            s."storyOrder",
            s.title,
            s."legalQuestion",
            s."summaryAi",
            s."conceptsAi",
            t.name AS topic_name,
            s.embedding <=> %s::vector AS distance
        FROM stories s
        LEFT JOIN topics t ON s."topicId" = t.id
        WHERE s.embedding IS NOT NULL
        ORDER BY s.embedding <=> %s::vector
        LIMIT %s
        """,
        (vec_literal, vec_literal, limit),
    )
    return [
        {
            "id":            r[0],
            "bookId":    r[1],
            "storyOrder":    r[2],
            "title":         r[3],
            "legalQuestion": r[4],
            "summaryAi":     r[5],
            "conceptsAi":    r[6] or [],
            "topicName":     r[7],
            "distance":      float(r[8]),
        }
        for r in cur.fetchall()
    ]


def format_result(idx: int, r: dict) -> str:
    """פורמט תוצאה בודדת לתצוגה."""
    similarity_pct = (1 - r["distance"]) * 100
    lines = [
        f"#{idx}  [{r['bookId']}-{r['storyOrder']}]  {r['title']}",
        f"     נושא: {r['topicName']}",
        f"     שאלה: {r['legalQuestion']}",
        f"     תקציר: {r['summaryAi']}",
        f"     מושגים: {', '.join(r['conceptsAi'])}",
        f"     מרחק: {r['distance']:.4f}  (דמיון: {similarity_pct:.1f}%)",
    ]
    return "\n".join(lines)


def run_search(query: str, limit: int, cur) -> None:
    print(f"\nחיפוש: {query!r}")
    print(f"מחפש {limit} סיפורים הקרובים ביותר...\n")

    vec = embed_query(query)
    results = search(cur, vec, limit)

    if not results:
        print("לא נמצאו תוצאות (האם הטבלה ריקה? האם יש embeddings?)")
        return

    for i, r in enumerate(results, 1):
        print(format_result(i, r))
        print()


def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description="חיפוש סמנטי בסיפורי הלכה")
    parser.add_argument("query", nargs="?", help="שאלת החיפוש (אם לא — מצב אינטראקטיבי)")
    parser.add_argument("--limit", "-k", type=int, default=DEFAULT_LIMIT,
                        help=f"כמה תוצאות להחזיר (ברירת מחדל: {DEFAULT_LIMIT})")
    args = parser.parse_args()

    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        print("ERROR: DATABASE_URL not set", file=sys.stderr)
        return 1
    if not os.environ.get("OPENAI_API_KEY"):
        print("ERROR: OPENAI_API_KEY not set", file=sys.stderr)
        return 1

    conn = psycopg2.connect(db_url)
    register_vector(conn)
    cur = conn.cursor()

    try:
        if args.query:
            run_search(args.query, args.limit, cur)
        else:
            print("מצב אינטראקטיבי. הקלידי שאלה ולחצי Enter. ריק = יציאה.")
            while True:
                try:
                    q = input("\n> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if not q:
                    break
                run_search(q, args.limit, cur)
        return 0
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
