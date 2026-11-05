"""
normalize_for_db.py — שלב 2: ai_enriched_output.jsonl → db_seed.json

JSON מנורמל אחד עם 8 מערכים (טבלאות), מוכן 1:1 ל-loader.

פורמט קלט נדרש לכל שורה:
  { "book": {"name": "..."}, "story": {...}, "shu": [...], "shas": [...] }

הערה: embedding לא נכלל בפלט. הוא ייווצר ב-DB עצמו ע"י generate_embeddings_db.py
אחרי שהדאטה ייטען (ראי load_to_db.py).
"""

from __future__ import annotations
import json, sys
from pathlib import Path
from typing import Any

INPUT_JSONL = "ai_enriched_output.jsonl"
OUTPUT_JSON = "db_seed.json"
SUMMARY_TXT = "seed_summary.txt"


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise ValueError(f"Bad JSON at line {n}: {e}")
    return rows


_HEB_VAL = {
    'א':1,'ב':2,'ג':3,'ד':4,'ה':5,'ו':6,'ז':7,'ח':8,'ט':9,
    'י':10,'כ':20,'ל':30,'מ':40,'נ':50,'ס':60,'ע':70,'פ':80,'צ':90,
    'ק':100,'ר':200,'ש':300,'ת':400,
    'ך':20,'ם':40,'ן':50,'ף':80,'ץ':90,  # final forms
}

def _heb_to_int(v: Any) -> int:
    if isinstance(v, int):
        return v
    s = str(v).strip().replace('׳', '').replace('״', '')  # strip geresh/gershayim
    if not s:
        return 0
    s = s.split('-')[0].split('–')[0].strip()  # take first of a range (e.g. לו-לז → לו)
    try:
        return int(s)
    except ValueError:
        total = 0
        for ch in s:
            val = _HEB_VAL.get(ch)
            if val is None:
                raise ValueError(f"Unknown Hebrew numeral character {ch!r} in {v!r}")
            total += val
        return total


def normalize(records: list[dict[str, Any]]) -> dict[str, Any]:
    books:         dict[str, dict[str, Any]] = {}          # book_name → {name}
    topics:        dict[tuple[str, str], dict[str, Any]] = {}   # (book_name, topic_name)
    shu_sections:  dict[str, dict[str, Any]] = {}
    shu_simanim:   dict[tuple[str, int], dict[str, Any]] = {}
    masechtot:     dict[str, dict[str, Any]] = {}
    shas_pages:    dict[tuple[str, int, str], dict[str, Any]] = {}

    stories:       list[dict[str, Any]] = []
    story_to_shu:  list[dict[str, Any]] = []
    story_to_shas: list[dict[str, Any]] = []

    seen_story_keys: set[tuple[str, int]] = set()
    seen_s2shu:  set[tuple[str, int, str, int, int]] = set()
    seen_s2shas: set[tuple[str, int, str, int, str]] = set()

    for rec in records:
        story = rec.get("story") or {}
        if not story:
            continue

        book_name = ((rec.get("book") or {}).get("name") or "").strip()
        if not book_name:
            raise ValueError(f"Record missing book.name: {rec!r:.200}")

        story_order = int(story["storyOrder"])
        skey = (book_name, story_order)

        if skey in seen_story_keys:
            raise ValueError(f"Duplicate story key {skey}")
        seen_story_keys.add(skey)

        books.setdefault(book_name, {"name": book_name})

        topic = story.get("topic") or {}
        topic_name = (topic.get("name") or "").strip()
        if not topic_name:
            raise ValueError(f"Story {skey} has no topic.name")
        tkey = (book_name, topic_name)
        if tkey not in topics:
            topics[tkey] = {
                "bookName": book_name, "name": topic_name,
                "orderIndex": topic.get("orderIndex") or (len(topics) + 1),
            }

        central_shu: dict[str, Any] | None = None

        flat_story = {
            "bookName":             book_name,
            "storyOrder":           story_order,
            "topicName":            topic_name,
            "title":                story.get("title", ""),
            "storyBody":            story.get("storyBody", ""),
            "legalQuestion":        story.get("legalQuestion", ""),
            "legalQuestionSource":  story.get("legalQuestionSource", "original"),
            "shortAnswer":          story.get("shortAnswer", ""),
            "expansion":            story.get("expansion"),
            "sourceReferencesText": story.get("sourceReferencesText"),
            "summaryAi":            story.get("summaryAi"),
            "conceptsAi":           story.get("conceptsAi") or [],
            "keywordsAi":           story.get("keywordsAi") or [],
            "conceptsFromIndex":    story.get("conceptsFromIndex") or [],
            "keywordsFromIndex":    story.get("keywordsFromIndex") or [],
            "videoUrl":             story.get("videoUrl"),
            "imageUrl":             story.get("imageUrl"),
            "centralShu":           None,
        }
        stories.append(flat_story)

        for shu in rec.get("shu") or []:
            section = (shu.get("section") or "").strip()
            raw_siman = shu.get("siman")
            raw_seif  = shu.get("seif", 0)
            title = shu.get("simanTitle")
            if not section or raw_siman is None:
                raise ValueError(f"Story {skey}: bad shu entry {shu!r}")
            try:
                siman = _heb_to_int(raw_siman)
                seif  = _heb_to_int(raw_seif)
            except ValueError as exc:
                raise ValueError(f"Story {skey}: bad shu entry {shu!r}") from exc
            shu_sections.setdefault(section, {"name": section})
            sim_key = (section, int(siman))
            if sim_key not in shu_simanim:
                shu_simanim[sim_key] = {"sectionName": section,
                                        "siman": int(siman), "title": title}
            elif not shu_simanim[sim_key]["title"] and title:
                shu_simanim[sim_key]["title"] = title
            if shu.get("isCentral"):
                if central_shu is None:
                    central_shu = {"sectionName": section, "siman": int(siman)}
                else:
                    print(f"WARNING: Story {skey} has multiple isCentral entries; keeping first.",
                          file=sys.stderr)
            link_key = (book_name, story_order, section, int(siman), int(seif))
            if link_key in seen_s2shu:
                continue
            seen_s2shu.add(link_key)
            story_to_shu.append({
                "bookName": book_name, "storyOrder": story_order,
                "sectionName": section, "siman": int(siman), "seif": int(seif),
            })

        flat_story["centralShu"] = central_shu

        for shas in rec.get("shas") or []:
            masechet = (shas.get("masechet") or "").strip()
            raw_daf = shas.get("daf")
            amud = (shas.get("amud") or "").strip()
            if not masechet or raw_daf is None:
                raise ValueError(f"Story {skey}: bad shas entry {shas!r}")
            try:
                daf = _heb_to_int(raw_daf)
            except ValueError as exc:
                raise ValueError(f"Story {skey}: bad shas entry {shas!r}") from exc
            if masechet not in masechtot:
                masechtot[masechet] = {"name": masechet, "orderIndex": len(masechtot) + 1}
            page_key = (masechet, int(daf), amud)
            shas_pages.setdefault(page_key, {"masechetName": masechet,
                                             "daf": int(daf), "amud": amud})
            link_key = (book_name, story_order, masechet, int(daf), amud)
            if link_key in seen_s2shas:
                continue
            seen_s2shas.add(link_key)
            story_to_shas.append({
                "bookName": book_name, "storyOrder": story_order,
                "masechetName": masechet, "daf": int(daf), "amud": amud,
                "sourceText": shas.get("sourceText"),
            })

    return {
        "books":         sorted(books.values(), key=lambda b: b["name"]),
        "topics":        sorted(topics.values(),
                                key=lambda t: (t["bookName"], t["orderIndex"])),
        "shu_sections":  sorted(shu_sections.values(), key=lambda s: s["name"]),
        "shu_simanim":   sorted(shu_simanim.values(),
                                key=lambda s: (s["sectionName"], s["siman"])),
        "masechtot":     sorted(masechtot.values(), key=lambda m: m["orderIndex"]),
        "shas_pages":    sorted(shas_pages.values(),
                                key=lambda p: (p["masechetName"], p["daf"], p["amud"])),
        "stories":       sorted(stories,
                                key=lambda s: (s["bookName"], s["storyOrder"])),
        "story_to_shu":  sorted(story_to_shu,
                                key=lambda r: (r["bookName"], r["storyOrder"],
                                              r["sectionName"], r["siman"], r["seif"])),
        "story_to_shas": sorted(story_to_shas,
                                key=lambda r: (r["bookName"], r["storyOrder"],
                                              r["masechetName"], r["daf"], r["amud"])),
    }


def validate(seed: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    book_keys     = {b["name"] for b in seed["books"]}
    topic_keys    = {(t["bookName"], t["name"]) for t in seed["topics"]}
    section_keys  = {s["name"] for s in seed["shu_sections"]}
    siman_keys    = {(s["sectionName"], s["siman"]) for s in seed["shu_simanim"]}
    masechet_keys = {m["name"] for m in seed["masechtot"]}
    page_keys     = {(p["masechetName"], p["daf"], p["amud"]) for p in seed["shas_pages"]}
    story_keys    = {(s["bookName"], s["storyOrder"]) for s in seed["stories"]}

    for s in seed["stories"]:
        if s["bookName"] not in book_keys:
            errors.append(f"Story {s['bookName']!r}-{s['storyOrder']}: unknown book")
        if (s["bookName"], s["topicName"]) not in topic_keys:
            errors.append(f"Story {s['bookName']!r}-{s['storyOrder']}: unknown topic {s['topicName']!r}")
        if s.get("centralShu") and (s["centralShu"]["sectionName"], s["centralShu"]["siman"]) not in siman_keys:
            errors.append(f"Story {s['bookName']!r}-{s['storyOrder']}: centralShu ({s['centralShu']['sectionName']!r}, {s['centralShu']['siman']}) not in shu_simanim")
    for r in seed["story_to_shu"]:
        if (r["bookName"], r["storyOrder"]) not in story_keys:
            errors.append(f"story_to_shu: unknown story {r['bookName']!r}-{r['storyOrder']}")
        if r["sectionName"] not in section_keys:
            errors.append(f"story_to_shu: unknown section {r['sectionName']!r}")
        if (r["sectionName"], r["siman"]) not in siman_keys:
            errors.append(f"story_to_shu: unknown siman ({r['sectionName']!r}, {r['siman']})")
    for r in seed["story_to_shas"]:
        if (r["bookName"], r["storyOrder"]) not in story_keys:
            errors.append(f"story_to_shas: unknown story {r['bookName']!r}-{r['storyOrder']}")
        if r["masechetName"] not in masechet_keys:
            errors.append(f"story_to_shas: unknown masechet {r['masechetName']!r}")
        if (r["masechetName"], r["daf"], r["amud"]) not in page_keys:
            errors.append(f"story_to_shas: unknown page ({r['masechetName']!r}, {r['daf']}, {r['amud']!r})")
    return errors


def make_summary(seed: dict[str, Any]) -> str:
    has_emb = sum(1 for s in seed["stories"] if s.get("embedding"))
    lines = [
        "DB seed summary",
        "================",
        f"books:         {len(seed['books'])}",
        f"topics:        {len(seed['topics'])}",
        f"shu_sections:  {len(seed['shu_sections'])}",
        f"shu_simanim:   {len(seed['shu_simanim'])}",
        f"masechtot:     {len(seed['masechtot'])}",
        f"shas_pages:    {len(seed['shas_pages'])}",
        f"stories:       {len(seed['stories'])}  ({has_emb} with embedding)",
        f"story_to_shu:  {len(seed['story_to_shu'])}",
        f"story_to_shas: {len(seed['story_to_shas'])}",
        "",
        "Books:",
    ]
    for b in seed["books"]:
        lines.append(f"  {b['name']}")
    lines += ["", "Topics:"]
    for t in seed["topics"]:
        lines.append(f"  [{t['bookName']}] #{t['orderIndex']} {t['name']}")
    lines.append("")
    lines.append("Shu sections:")
    for s in seed["shu_sections"]:
        count = sum(1 for x in seed["shu_simanim"] if x["sectionName"] == s["name"])
        lines.append(f"  {s['name']}  ({count} simanim)")
    lines.append("")
    lines.append("Masechtot:")
    for m in seed["masechtot"]:
        count = sum(1 for x in seed["shas_pages"] if x["masechetName"] == m["name"])
        lines.append(f"  #{m['orderIndex']} {m['name']}  ({count} pages)")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    in_path  = Path(argv[1]) if len(argv) > 1 else Path(INPUT_JSONL)
    out_path = Path(argv[2]) if len(argv) > 2 else Path(OUTPUT_JSON)
    sum_path = Path(SUMMARY_TXT)

    if not in_path.exists():
        print(f"ERROR: input not found: {in_path}", file=sys.stderr)
        return 1

    records = load_jsonl(in_path)
    has_emb = sum(1 for r in records if (r.get("story") or {}).get("embedding"))
    print(f"Loaded {len(records)} records from {in_path}  ({has_emb} with embedding)")

    seed = normalize(records)
    errors = validate(seed)
    if errors:
        print(f"\nVALIDATION FAILED ({len(errors)} errors):", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 2

    out_path.write_text(json.dumps(seed, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = make_summary(seed)
    sum_path.write_text(summary, encoding="utf-8")

    print()
    print(summary)
    print(f"\nWrote: {out_path}\nSummary: {sum_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
