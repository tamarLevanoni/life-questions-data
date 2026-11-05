import os
import csv
import psycopg2
from pathlib import Path

CSV_PATH = Path("book2_expansions_from_rtf_single_newline.csv")

def load_dotenv():
    p = Path(".env")
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_dotenv()

db_url = os.environ["DATABASE_URL"]

rows = []
with CSV_PATH.open(encoding="utf-8-sig", newline="") as f:
    reader = csv.DictReader(f)
    for row in reader:
        rows.append((row["expansion"], row["id"]))

conn = psycopg2.connect(db_url)
cur = conn.cursor()

try:
    cur.executemany(
        '''
        UPDATE stories
        SET "expansion" = %s,
            "updatedAt" = NOW()
        WHERE id = %s
        ''',
        rows
    )
    conn.commit()
    print(f"Updated {cur.rowcount} rows")
except Exception as e:
    conn.rollback()
    raise
finally:
    cur.close()
    conn.close()