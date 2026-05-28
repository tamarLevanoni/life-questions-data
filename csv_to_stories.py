"""
csv_to_stories.py — שלב 1: CSV → ai_enrichment_input.jsonl

עושה:
- גימטריה (כו=26, תכא=421, שע"ח=378).
- הרחבת קיצורי שו"ע (חו"מ=חושן משפט וכו').
- ניקוי טקסט (PDF column wrap).
- shas_refs → רשימה מובנית (מפוצלת ב-";").
- shu refs ראשי + additional_exact_shu_refs → רשומות StoryToShu נפרדות.
- concepts מ-CSV → conceptsManual (שדה ביניים; ימוזג ב-Phase 2).
- מתעלם: source_page, shu_siman_hebrew, keywords, exact_shu_refs_from_expansion.
"""

from __future__ import annotations
import csv, json, re, sys
from pathlib import Path
from typing import Any

INPUT_CSV    = "stories.csv"
OUTPUT_JSONL = "ai_enrichment_input.jsonl"
ERRORS_JSONL = "csv_parse_errors.jsonl"

HEBREW_VALUES: dict[str, int] = {
    "א":1,"ב":2,"ג":3,"ד":4,"ה":5,"ו":6,"ז":7,"ח":8,"ט":9,
    "י":10,"כ":20,"ל":30,"מ":40,"נ":50,"ס":60,"ע":70,"פ":80,"צ":90,
    "ק":100,"ר":200,"ש":300,"ת":400,
    "ך":20,"ם":40,"ן":50,"ף":80,"ץ":90,
}

SECTION_ABBREV: dict[str, str] = {
    'חו"מ': "חושן משפט", 'או"ח': "אורח חיים",
    'יו"ד': "יורה דעה",  'אה"ע': "אבן העזר",
}

RE_SHU_REF            = re.compile(r'^\s*(\S+?)\s+סימן\s+([א-ת"\']+)(?:\s+סעיף\s+([א-ת"\'\-]+))?\s*$')
RE_SIMAN_TITLE        = re.compile(r'סימן\s+([א-ת"\']+)')
RE_SHAS_REF_WITH_AMUD = re.compile(r'^\s*(.+?)\s+([א-ת"\']+)\s+(?:ע[״"]\s*|עמוד\s+)([אב])\s*$')
RE_SHAS_REF_NO_AMUD   = re.compile(r'^\s*(.+)\s+([א-ת"\'\-]+)\s*$')


def expand_hebrew_range(s: str) -> list[int]:
    """'א-ג' → [1,2,3]  |  'יז-יח' → [17,18]  |  'א' → [1]"""
    parts = s.strip().split("-", 1)
    start = hebrew_to_int(parts[0])
    if len(parts) == 1:
        return [start]
    end = hebrew_to_int(parts[1])
    return list(range(start, end + 1))


def normalize_quotes(s: str) -> str:
    return (s.replace("״", '"').replace("“", '"').replace("”", '"')
             .replace("׳", "'").replace("‘", "'").replace("’", "'"))


def hebrew_to_int(s: str) -> int:
    s = normalize_quotes(s).replace('"', "").replace("'", "").strip()
    if not s:
        raise ValueError("empty hebrew number")
    total = 0
    for ch in s:
        if ch not in HEBREW_VALUES:
            raise ValueError(f"unknown hebrew letter: {ch!r} in {s!r}")
        total += HEBREW_VALUES[ch]
    return total


def expand_section(abbrev: str) -> str:
    cleaned = normalize_quotes(abbrev).strip()
    if cleaned in SECTION_ABBREV:
        return SECTION_ABBREV[cleaned]
    if cleaned in set(SECTION_ABBREV.values()):
        return cleaned
    raise ValueError(f"unknown section abbreviation: {abbrev!r}")


def clean_text(s: str | None) -> str:
    if not s:
        return ""
    return re.sub(r"\s+", " ", s).strip()


def split_semicolon(s: str | None) -> list[str]:
    if not s:
        return []
    return [p.strip() for p in re.split(r"\s*;\s*", s.strip()) if p.strip()]


def parse_shas_ref(raw: str) -> list[dict[str, Any]]:
    raw = normalize_quotes(raw).strip()
    m = RE_SHAS_REF_WITH_AMUD.match(raw)
    if m:
        return [{
            "masechet":   m.group(1).strip(),
            "daf":        hebrew_to_int(m.group(2).strip()),
            "amud":       m.group(3).strip(),
            "sourceText": None,
        }]
    m = RE_SHAS_REF_NO_AMUD.match(raw)
    if m:
        masechet = m.group(1).strip()
        return [
            {"masechet": masechet, "daf": d, "amud": None, "sourceText": None}
            for d in expand_hebrew_range(m.group(2).strip())
        ]
    raise ValueError(f"bad shas ref format: {raw!r}")


def parse_shu_ref(raw: str) -> list[dict[str, Any]]:
    raw = normalize_quotes(raw).strip()
    m = RE_SHU_REF.match(raw)
    if not m:
        raise ValueError(f"bad shu ref format: {raw!r}")
    section = expand_section(m.group(1).strip())
    siman   = hebrew_to_int(m.group(2).strip())
    seifs: list[int | None] = expand_hebrew_range(m.group(3).strip()) if m.group(3) else [None]
    return [{"section": section, "siman": siman, "seif": s, "simanTitle": None} for s in seifs]


def build_record(row: dict[str, str], topic_order_map: dict[tuple[int, str], int],
                 warnings: list[str]) -> dict[str, Any]:
    book_number = int(row["book_number"])
    story_order = int(row["story_number"])
    topic_name  = row["topic"].strip()

    tkey = (book_number, topic_name)
    if tkey not in topic_order_map:
        topic_order_map[tkey] = len(topic_order_map) + 1

    concepts_manual = split_semicolon(row.get("concepts"))
    keywords_from_index = split_semicolon(row.get("keywords"))

    shu_refs: list[dict[str, Any]] = []
    seen_shu: set[tuple[str, int, Any]] = set()

    siman_title_raw = clean_text(row.get("siman_title", ""))
    siman_title_extracted = None
    m_paren = re.search(r'\(([^)]+)\)', siman_title_raw)
    if m_paren:
        siman_title_extracted = m_paren.group(1).strip()

    # חלץ מספר הסימן מ-siman_title לצורך השוואה
    siman_title_siman_num: int | None = None
    m_siman = RE_SIMAN_TITLE.search(normalize_quotes(siman_title_raw))
    if m_siman:
        try:
            siman_title_siman_num = hebrew_to_int(m_siman.group(1))
        except ValueError:
            pass

    for raw in split_semicolon(row.get("shulchan_aruch_sources")):
        try:
            for ref in parse_shu_ref(raw):
                if siman_title_siman_num is not None and ref["siman"] == siman_title_siman_num:
                    ref["simanTitle"] = siman_title_extracted
                key = (ref["section"], ref["siman"], ref["seif"])
                if key not in seen_shu:
                    shu_refs.append(ref); seen_shu.add(key)
        except ValueError as e:
            warnings.append(f"shu ref skipped {raw!r}: {e}")

    # אם הסימן מ-siman_title לא מופיע כלל ב-shulchan_aruch_sources — נוסיף ref ללא סעיף
    if siman_title_siman_num is not None:
        already_present = any(r["siman"] == siman_title_siman_num for r in shu_refs)
        if not already_present:
            section = shu_refs[0]["section"] if shu_refs else None
            if section is None:
                for raw in split_semicolon(row.get("shulchan_aruch_sources")):
                    for abbrev in SECTION_ABBREV:
                        if normalize_quotes(raw).strip().startswith(normalize_quotes(abbrev)):
                            try:
                                section = expand_section(abbrev)
                            except ValueError:
                                pass
                            break
                    if section:
                        break
            if section:
                shu_refs.insert(0, {
                    "section":    section,
                    "siman":      siman_title_siman_num,
                    "seif":       None,
                    "simanTitle": siman_title_extracted,
                })

    shas_refs: list[dict[str, Any]] = []
    seen_shas: set[tuple[str, int, str | None]] = set()
    for raw in split_semicolon(row.get("shas_sources")):
        try:
            for ref in parse_shas_ref(raw):
                key = (ref["masechet"], ref["daf"], ref["amud"])
                if key in seen_shas:
                    continue
                seen_shas.add(key); shas_refs.append(ref)
        except ValueError as e:
            warnings.append(f"shas ref skipped {raw!r}: {e}")

    # אם אותו מסכת+דף קיים גם עם amud=null וגם עם amud מפורש — מסיר את null
    explicit_keys: set[tuple[str, int]] = {
        (r["masechet"], r["daf"]) for r in shas_refs if r["amud"] is not None
    }
    shas_refs = [
        r for r in shas_refs
        if r["amud"] is not None or (r["masechet"], r["daf"]) not in explicit_keys
    ]

    story = {
        "bookNumber": book_number, "storyOrder": story_order,
        "topic": {"bookNumber": book_number, "name": topic_name,
                  "orderIndex": topic_order_map[tkey]},
        "title":                clean_text(row["title"]),
        "storyBody":            clean_text(row["story_body"]),
        "legalQuestion":        clean_text(row["legal_question"]),
        "legalQuestionSource":  None,
        "shortAnswer":          clean_text(row["short_answer"]),
        "expansion":            clean_text(row["expansion"]) or None,
        "sourceReferencesText": "; ".join(split_semicolon(row.get("other_sources"))) or None,
        "summaryAi":            None,
        "conceptsAi":           [],
        "keywordsAi":           [],
        "conceptsFromIndex":    concepts_manual,
        "keywordsFromIndex":    keywords_from_index,
        "videoUrl":             None,
        "imageUrl":             None,
    }
    return {"story": story, "shu": shu_refs, "shas": shas_refs}


def main(argv: list[str]) -> int:
    in_path  = Path(argv[1]) if len(argv) > 1 else Path(INPUT_CSV)
    out_path = Path(argv[2]) if len(argv) > 2 else Path(OUTPUT_JSONL)
    err_path = Path(ERRORS_JSONL)

    if not in_path.exists():
        print(f"ERROR: input CSV not found: {in_path}", file=sys.stderr)
        return 1

    for p in [out_path, err_path]:
        p.unlink(missing_ok=True)

    topic_order_map: dict[tuple[int, str], int] = {}
    ok = failed = 0

    with in_path.open("r", encoding="utf-8-sig", newline="") as f, \
         out_path.open("w", encoding="utf-8") as out_f, \
         err_path.open("w", encoding="utf-8") as err_f:
        reader = csv.DictReader(f)
        for line_num, row in enumerate(reader, 2):
            warnings: list[str] = []
            try:
                rec = build_record(row, topic_order_map, warnings)
                out_f.write(json.dumps(rec, ensure_ascii=False) + "\n"); ok += 1
                if warnings:
                    err_f.write(json.dumps({
                        "line": line_num, "level": "warning",
                        "key": f"{row.get('book_number')}-{row.get('story_number')}",
                        "issues": warnings,
                    }, ensure_ascii=False) + "\n")
            except Exception as e:
                err_f.write(json.dumps({
                    "line": line_num, "level": "error",
                    "key": f"{row.get('book_number')}-{row.get('story_number')}",
                    "error": str(e), "row": row,
                }, ensure_ascii=False) + "\n")
                failed += 1
                print(f"[line {line_num}] FAILED: {e}", file=sys.stderr)

    print(f"\nDone. ok={ok} failed={failed}\n  output: {out_path}\n  errors: {err_path}")
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
