import pdfplumber
import json
import re
import datetime
from dateutil import parser
from dotenv import load_dotenv
import os
from services.llm_providers.provider_manager import provider_manager
from services.aicte_engine import to_int, extract_years
import time

load_dotenv()

def _parse_date(s, now):
    s = str(s or "").strip()
    if not s:
        return None
    if s.lower() in ("present", "current", "till date", "today", "now", "ongoing"):
        return now
    s = re.sub(r"['’](\d{2})\b", r" 20\1", s)
    try:
        return parser.parse(s, default=datetime.datetime(now.year, 1, 1))
    except Exception:
        return None


def _months(a, b):
    return (b.year - a.year) * 12 + (b.month - a.month)


def _union_years(intervals):
    """Years covered by the union of intervals, so overlapping jobs aren't double counted."""
    total, cs, ce = 0, None, None
    for s, e in sorted(intervals):
        if ce is None or s > ce:
            if ce is not None:
                total += _months(cs, ce)
            cs, ce = s, e
        else:
            ce = max(ce, e)
    if ce is not None:
        total += _months(cs, ce)
    return round(total / 12.0, 1)


def compute_experience(entries, phd_completion_year=None):
    now = datetime.datetime.now()
    m = re.search(r"(19|20)\d{2}", str(phd_completion_year or ""))
    phd_dt = datetime.datetime(int(m.group()), 7, 1) if m else None

    allv, academic, industry, post_phd, senior = [], [], [], [], []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        s, en = _parse_date(e.get("start"), now), _parse_date(e.get("end"), now)
        if not s or not en or en <= s:
            continue
        iv = (s, en)
        allv.append(iv)
        is_acad = str(e.get("type", "")).lower() in ("teaching", "research")
        (academic if is_acad else industry).append(iv)
        # The norm asks for post-Ph.D. experience, regardless of whether the
        # post-award role is teaching, research, or industry.
        if phd_dt and en > phd_dt:
            post_phd.append((max(s, phd_dt), en))
        d = str(e.get("designation", "")).lower()
        # Associate Professor level OR ABOVE (Professor counts, Assistant/Adjunct/Visiting don't)
        if is_acad and "professor" in d and not any(x in d for x in ("assistant", "adjunct", "visiting")):
            senior.append(iv)

    t, i, tot = _union_years(academic), _union_years(industry), _union_years(allv)
    return {"teaching_years": t, "industrial_years": i, "post_phd_years": _union_years(post_phd),
            "assoc_prof_years": _union_years(senior), "total_years": tot,
            "details": f"Teaching/Research: {t} Yrs, Industry: {i} Yrs (Total: {tot} Yrs)"}


def _declared_experience(text):
    """Extract explicit experience claims so they can be reconciled with dates."""
    clean = re.sub(r"\s+", " ", str(text or "")).lower()

    def find(pattern):
        m = re.search(pattern, clean)
        return extract_years(m.group(1)) if m else 0.0

    total = find(r"(?:total|overall|รวม)\s+(?:professional\s+)?experience\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*(?:\+\s*)?(?:years?|yrs?)")
    if not total:
        total = find(r"(\d+(?:\.\d+)?)\s*(?:\+\s*)?(?:years?|yrs?)\s+(?:of\s+)?(?:total\s+)?experience")
    if not total:
        total = find(r"(\d+(?:\.\d+)?)\s*(?:\+\s*)?(?:years?|yrs?)\s+of\s+(?:professional|industry|industrial|work)\s+experience")
    if not total:
        total = find(r"(\d+(?:\.\d+)?)\s*(?:\+\s*)?(?:years?|yrs?)\s+of\s+(?:university\s+)?(?:teaching|professional|industry|industrial|work).*?experience")
    teaching = find(r"(?:teaching|academic)\s+experience\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)")
    if not teaching:
        teaching = find(r"(\d+(?:\.\d+)?)\s*(?:\+\s*)?(?:years?|yrs?)\s+of\s+(?:university\s+)?teaching\b")
    industry = find(r"(?:industrial|industry|corporate)\s+experience\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)")
    if not industry:
        industry = find(r"(\d+(?:\.\d+)?)\s*(?:\+\s*)?(?:years?|yrs?)\s+of\s+(?:industrial|industry|corporate)\s+experience")
    return {"total_years": total, "teaching_years": teaching, "industrial_years": industry}


_PUBLICATION_HEADINGS = re.compile(
    r"^\s*(?:(?:research|selected|list of)\s+)?publications?\s*(?:[=:].*)?$",
    re.IGNORECASE,
)
_SECTION_HEADINGS = re.compile(
    r"^\s*(?:education|academics?|experience|professional experience|teaching\s*&\s*leadership\s+experience|"
    r"research\s*&\s*publications?|"
    r"teaching|research projects?|certifications?|skills?|patents?|"
    r"projects?|awards?|references?|additional information|positions? of responsibility|"
    r"sponsored research.*|consultancy.*|professional memberships.*|memberships.*|"
    r"continuous? up[- ]skilling.*|research supervision.*|academic service.*|"
    r"research leadership.*|research projects?.*|technical skills.*|languages?|achievements?)\s*$",
    re.IGNORECASE,
)

_PUBLICATION_BOUNDARY_HEADINGS = re.compile(
    r"^\s*(?:patents?(?:\s+published)?|books?\s+(?:authored|list)|textbooks?\s+(?:authored|list)|"
    r"edited books?|grants?(?:\s+and\s+funding)?|consultancy|teaching\s*&\s*leadership\s+experience|"
    r"education(?:al)?|professional memberships?|personal information|declaration|"
    r"teaching\s*(?:&|and)\s*research interests?|technical projects?|professional experience|"
    r"academic service(?:\s*&\s*achievements)?|fdp(?:/\s*events?\s*organized)?|"
    r"events?\s*organized|workshops?|training|under review)\b",
    re.IGNORECASE,
)


def _publication_entries_from_text(text):
    """Extract publication blocks and conservatively classify indexed journals.

    LLMs frequently under-count compact CV publication sections or count books and
    conference papers as journals. This pass uses only visible section structure
    and explicit venue/indexing cues; it never invents a publication.
    """
    lines = [re.sub(r"\s+", " ", line).strip() for line in str(text or "").splitlines()]
    start = next((i + 1 for i, line in enumerate(lines) if _PUBLICATION_HEADINGS.match(line)), None)
    if start is None:
        return None

    section = []
    for line in lines[start:]:
        if (
            (_SECTION_HEADINGS.match(line) and not re.search(r"publication", line, re.IGNORECASE))
            or _PUBLICATION_BOUNDARY_HEADINGS.match(line)
        ):
            break
        if line:
            section.append(line)

    blocks = []
    current = []
    current_kind = ""
    for line in section:
        lower = line.lower().strip(" .:")
        if re.fullmatch(r"(?:international\s+)?journal(?:\s+(?:papers?|publications?))?\s*\(\s*\d+\s*\)", lower):
            if current:
                blocks.append((current_kind or "other", " ".join(current)))
                current = []
            current_kind = "journal"
            continue
        if re.fullmatch(r"conference\s+(?:papers?|publications?)\s*\(\s*\d+\s*\)", lower):
            if current:
                blocks.append((current_kind or "other", " ".join(current)))
                current = []
            current_kind = "conference"
            continue
        if lower in {"book publication", "book publications"}:
            # A heading can follow the previous block (for example a book
            # publication list followed by a journal publication list). Flush
            # it before changing the classification for the next block.
            if current:
                blocks.append((current_kind or "other", " ".join(current)))
                current = []
            current_kind = "book"
            continue
        if lower in {"journal publication", "journal publications"}:
            if current:
                blocks.append((current_kind or "other", " ".join(current)))
                current = []
            current_kind = "journal"
            continue

        starts_entry = bool(
            re.match(r"^(?:[•●▪*-]\s+|\d{1,3}[.)]\s+|(?:19|20)\d{2}\s*[|:,-])", line)
            or (re.search(r"\b\d{1,2}/\d{1,2}/\d{4}\b", line) and len(line) > 25)
        )
        # Ignore explanatory prose before the first publication record. It is
        # not itself a publication and otherwise becomes a false entry.
        if not starts_entry and not current and re.search(
            r"\b(?:journal|research) publications?\b|paper records?|listed below",
            line,
            re.IGNORECASE,
        ):
            continue
        if starts_entry and current:
            blocks.append((current_kind, " ".join(current)))
            current = []
        if starts_entry:
            current_kind = current_kind or "other"
        current.append(line)
    if current:
        blocks.append((current_kind, " ".join(current)))

    # A short sentence such as "6 journal publications listed below" may be
    # the only count signal for a compact academic CV.
    if not blocks:
        count_match = re.search(r"(\d+)\s+(?:indexed\s+)?journal publications?", " ".join(section), re.IGNORECASE)
        if count_match:
            count = int(count_match.group(1))
            return [{"title": "", "venue": "", "type": "journal", "indexed": True} for _ in range(count)]
        return None

    # Some CVs use a title/venue/date layout without bullets or numbering. In
    # that layout the line containing the venue is the most reliable record
    # boundary. Use only explicit venue-like lines and only when the normal
    # block parser collapsed multiple records into one.
    if len(blocks) == 1:
        venue_lines = [
            line for line in section
            if re.match(r"^(?:ACM\b|International Journal\b|IEEE\b|Springer\b|Elsevier\b|"
                        r"Journal of\b|International Conference\b)", line, re.IGNORECASE)
        ]
        if len(venue_lines) > 1:
            return [{
                "title": "",
                "venue": line,
                "type": "conference" if re.search(r"conference|autoui", line, re.IGNORECASE) else "journal",
                "indexed": bool(re.search(r"international journal|journal of|scie|scopus|ugc|aicte", line, re.IGNORECASE)),
            } for line in venue_lines]

    indexed_cues = (
        "scie", "scopus", "ugc", "aicte", "journal", "volume", "issue", "issn",
        "international journal", "expert systems with applications", "aibi research",
        "ijrte", "ijca", "information sciences", "applied soft computing",
        "ieee access", "knowledge-based systems", "information processing & management",
    )
    excluded_cues = ("book", "conference", "proceedings", "symposium", "autoui")
    # When a list explicitly annotates its records with Scopus/SCI/etc., do
    # not assume that every other item under a "Journal" heading is indexed.
    # This keeps mixed lists (journals, book chapters, and conference papers)
    # conservative while preserving the legacy treatment of unannotated
    # journal-only lists.
    strict_indexing = any(
        any(cue in block.lower() for cue in ("scopus", "scie", "ugc", "aicte"))
        for _, block in blocks
    )
    entries = []
    for kind, block in blocks:
        lower = block.lower()
        is_indexed = any(cue in lower for cue in indexed_cues) if strict_indexing else (
            kind == "journal" or any(cue in lower for cue in indexed_cues)
        )
        if kind in {"conference", "book"} or any(cue in lower for cue in excluded_cues):
            is_indexed = False
        entries.append({
            "title": re.sub(r"^[•●▪*-]\s*", "", block).strip(),
            "venue": "",
            "type": kind or ("journal" if is_indexed else "other"),
            "indexed": bool(is_indexed),
        })
    return entries


def _numbered_publication_summary(text):
    """Count explicitly indexed journal records in a labelled numbered list.

    This is intentionally narrower than the general publication parser.  It
    applies only when a CV labels sections such as ``International Journal
    (21)`` and ``Conference Papers (12)``.  Those labels let us exclude
    Scopus-indexed conference proceedings from the AICTE journal count.
    """
    lines = [re.sub(r"\s+", " ", line).strip() for line in str(text or "").splitlines()]
    start = next((i + 1 for i, line in enumerate(lines) if _PUBLICATION_HEADINGS.match(line)), None)
    if start is None:
        return None

    records, current, kind = [], [], None
    saw_labelled_category = False
    for line in lines[start:]:
        lower = line.lower().strip(" .:")
        if _PUBLICATION_BOUNDARY_HEADINGS.match(line):
            break
        if re.fullmatch(r"(?:international\s+)?journal(?:\s+(?:papers?|publications?))?\s*\(\s*\d+\s*\)", lower):
            if current:
                records.append((kind, " ".join(current)))
                current = []
            kind, saw_labelled_category = "journal", True
            continue
        if re.fullmatch(r"conference\s+(?:papers?|publications?)\s*\(\s*\d+\s*\)", lower):
            if current:
                records.append((kind, " ".join(current)))
                current = []
            kind, saw_labelled_category = "conference", True
            continue
        if re.match(r"^\d{1,3}[.)]\s+", line):
            if current:
                records.append((kind, " ".join(current)))
            current = [line]
        elif current:
            current.append(line)
    if current:
        records.append((kind, " ".join(current)))
    if not saw_labelled_category or not records:
        return None

    indexed_cues = ("scopus", "scie", "ssci", "ugc care", "aicte")
    indexed = sum(
        1 for record_kind, record in records
        if record_kind == "journal"
        and any(cue in record.lower() for cue in indexed_cues)
        and not re.search(r"\bbook\s+chapter\b", record, re.I)
    )
    return {"total_publications": len(records), "total_indexed_publications": indexed}


def _coerce_publication_indexed(value):
    """Convert provider booleans such as ``true``/``"true"`` safely."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "1", "yes", "y"}


def _explicit_indexed_publication_count(text):
    """Read an explicitly stated indexed-publication count from the CV.

    Large academic CVs commonly provide a reliable summary count near the
    profile section even when their detailed publication list is too long for
    a provider to reproduce as individual JSON records.
    """
    clean = re.sub(r"\s+", " ", str(text or "")).lower()
    patterns = (
        r"(?:number|no\.?)[\s-]+of\s+publications?\s+indexed\s+in\s+scopus\s*[:\-]?\s*(\d+)",
        r"(\d+)\s*\+?\s+scopus[- ]indexed\s+(?:research\s+)?(?:articles?|papers?|publications?)",
    )
    counts = []
    for pattern in patterns:
        counts.extend(int(value) for value in re.findall(pattern, clean))
    return max(counts) if counts else 0


def _explicit_publication_summary_counts(text):
    """Read conservatively stated publication totals from a CV summary table.

    This handles faculty CVs that state the journal, conference and book-chapter
    totals before printing several pages of citations.  It never tries to infer
    a count from journal names or individual citation formatting.
    """
    clean = re.sub(r"\s+", " ", str(text or ""))
    lower = clean.lower()

    def find_count(pattern):
        match = re.search(pattern, lower, re.IGNORECASE)
        return int(match.group(1)) if match else 0

    journal_total = find_count(r"journal\s+(?:papers?|publications?)\s*(?:\(\s*total\s*\))?\s*(?:[:|\-]|\()?\s*(\d+)")
    conference_total = find_count(r"conference\s+(?:papers?|publications?)\s*(?:[:|\-]|\()?\s*(\d+)")
    book_chapter_total = find_count(r"book\s+chapters?\s*(?:[:|\-]|\()?\s*(\d+)")
    category_total = journal_total + conference_total + book_chapter_total
    explicitly_declared_total = find_count(
        r"(?:list|number)\s+of\s+publications?\s*(?:[:=\-]|is)?\s*(\d+)"
    )

    indexed_journal = find_count(r"(\d+)\s+(?:internationally\s+)?indexed\s+journal\s+(?:papers?|publications?)")
    if not indexed_journal:
        # Example: "Journal Papers (Total) 26 8 SCIE, 10 Scopus, others UGC Care".
        indexed_journal = find_count(
            r"journal\s+papers?\s*(?:\(\s*total\s*\))?\s*[:|\-]?\s*(\d+)\s+\d+\s+scie.*?(?:scopus|ugc\s*care)"
        )

    return {
        "total_publications": max(category_total, explicitly_declared_total),
        "total_indexed_publications": indexed_journal,
    }


def reconcile_publication_counts(parsed_json, resume_text=""):
    """Make publication totals agree with per-publication entries.

    The local parser is the primary source for a recognised publication section.
    A legacy provider-supplied ``publication_entries`` array is accepted only
    for backward compatibility.  Detailed entries are deliberately discarded
    from the final candidate JSON: AICTE scoring needs accurate aggregate
    counts, while retaining an unbounded citation list increases LLM output
    tokens without improving the score.
    """
    if not isinstance(parsed_json, dict):
        raise ValueError("Resume extraction provider did not return an object")

    text_entries = _publication_entries_from_text(resume_text) if resume_text else None
    provider_entries = parsed_json.get("publication_entries")
    entries = text_entries if text_entries is not None else provider_entries
    reported_total = to_int(parsed_json.get("total_publications"))
    reported_indexed = to_int(parsed_json.get("total_indexed_publications"))
    heuristic_total = reported_total
    heuristic_indexed = reported_indexed

    if isinstance(entries, list):
        normalized_entries = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            normalized = dict(entry)
            normalized["indexed"] = _coerce_publication_indexed(normalized.get("indexed"))
            normalized_entries.append(normalized)
        heuristic_total = len(normalized_entries)
        heuristic_indexed = sum(
            1 for entry in normalized_entries if entry["indexed"]
        )
    else:
        heuristic_total = reported_total
        heuristic_indexed = reported_indexed

    # Preserve explicit summary counts when a long CV's detailed records were
    # collapsed by the LLM. A post-Ph.D. indexed count is a subset of the
    # all-career indexed count, so it is also a safe lower bound when the
    # provider emitted an inconsistent aggregate.
    explicit_indexed = _explicit_indexed_publication_count(resume_text)
    summary_counts = _explicit_publication_summary_counts(resume_text)
    post_phd_indexed = to_int(parsed_json.get("scopus_post_phd_publications"))
    # If an explicit total disagrees with the locally split citation blocks,
    # the blocks have crossed a section boundary.  Do not turn that parser
    # artifact into an indexed-paper claim.
    use_heuristic_indexed = not (
        text_entries is not None and summary_counts["total_publications"] >= 2
    )
    parsed_json["total_indexed_publications"] = max(
        reported_indexed,
        heuristic_indexed if use_heuristic_indexed else 0,
        explicit_indexed,
        summary_counts["total_indexed_publications"],
        post_phd_indexed,
    )
    # A visible publication summary table is stronger evidence than a
    # heuristic citation-list parser: lists frequently include "under review"
    # items, repeated book chapters, or heading fragments.  Retain the parser
    # only when the CV does not declare a meaningful summary total.
    if summary_counts["total_publications"] >= 2:
        parsed_json["total_publications"] = summary_counts["total_publications"]
    elif explicit_indexed:
        # The CV explicitly states only its Scopus/SCI total.  A local parser
        # can split long numbered bibliography pages into spurious records, so
        # the declared indexed total is the safe total lower bound here.
        parsed_json["total_publications"] = max(reported_total, explicit_indexed)
    else:
        parsed_json["total_publications"] = max(
            reported_total,
            heuristic_total,
            explicit_indexed,
            summary_counts["total_publications"],
        )
    # Publication entries can be hundreds of records long. They are local
    # reconciliation evidence, not report JSON, so never retain them here.
    parsed_json.pop("publication_entries", None)
    return parsed_json


def normalize_extracted_resume(parsed_json, resume_text):
    """Normalize LLM output before it reaches AICTE and matching logic."""
    if not isinstance(parsed_json, dict):
        raise ValueError("Resume extraction provider did not return an object")
    parsed_json["candidate_name"] = parsed_json.get("candidate_name") or parsed_json.get("Name") or "Unknown Candidate"

    for key in ("scopus_post_phd_publications", "total_indexed_publications", "total_publications"):
        parsed_json[key] = to_int(parsed_json.get(key))
    extras = parsed_json.setdefault("extra_academic_fields", {})
    for key in ("phd_guidance_count", "phd_guidance_ongoing", "h_index", "citation_count"):
        extras[key] = to_int(extras.get(key))

    reconcile_publication_counts(parsed_json, resume_text)

    # Preserve every directly dated employer record.  This is especially
    # important for multi-page faculty CVs where a single role has several
    # bullet points and a compact LLM input can otherwise omit middle roles.
    local_jobs = _local_employment_records(resume_text)
    llm_jobs = [entry for entry in (parsed_json.get("experience_entries") or []) if isinstance(entry, dict)]
    if local_jobs:
        merged_jobs = []
        seen_jobs = set()

        def add_job(entry):
            normalized = {key: entry.get(key, "") for key in ("designation", "organization", "type", "start", "end")}
            key = tuple(str(normalized[field]).casefold() for field in ("designation", "start", "end"))
            if key not in seen_jobs:
                seen_jobs.add(key)
                merged_jobs.append(normalized)

        for entry in local_jobs:
            add_job(entry)
        for entry in llm_jobs:
            add_job(entry)
        parsed_json["experience_entries"] = merged_jobs

        employers = []
        for entry in merged_jobs:
            employer = str(entry.get("organization") or "").strip()
            if employer and employer != "Not Mentioned" and employer not in employers:
                employers.append(employer)
        parsed_json["previous_employers"] = employers

    phd = (parsed_json.get("qualification") or {}).get("phd") or {}
    phd_year = phd.get("completion_year") if str(phd.get("status", "")).lower() == "completed" else None
    computed = compute_experience(parsed_json.get("experience_entries"), phd_year)
    stated = parsed_json.get("declared_experience_years") or {}
    detected = _declared_experience(resume_text)
    stated = {
        key: extract_years(stated.get(key) or detected.get(key))
        for key in ("total_years", "teaching_years", "industrial_years")
    }
    computed["date_derived_total_years"] = computed.get("total_years", 0.0)
    computed["stated_total_years"] = stated["total_years"]
    for key in ("total_years", "teaching_years", "industrial_years"):
        # An explicit bounded claim such as "2.5+ years of industry experience"
        # should not be discarded merely because the CV's dates are incomplete.
        if 0 < stated[key] <= 50:
            computed[key] = max(computed.get(key, 0.0), stated[key])
    if not computed.get("total_years"):
        computed["total_years"] = round(computed.get("teaching_years", 0) + computed.get("industrial_years", 0), 1)
    computed["details"] = (f"Teaching/Research: {computed['teaching_years']} Yrs, "
                            f"Industry: {computed['industrial_years']} Yrs (Total: {computed['total_years']} Yrs)")
    parsed_json["experience"] = computed
    return parsed_json


def calculate_total_experience(experiences):
    total_months = 0
    now = datetime.datetime.now()
    
    for exp in experiences:
        duration_str = exp.get("duration", "")
        if not duration_str:
            continue
            
        # Clean up formats like "Aug'25" or "Aug’25" to "Aug 2025"
        duration_str = re.sub(r'[\'’](\d{2})\b', r' 20\1', duration_str)
            
        parts = re.split(r'\s*(?:-|to|–)\s*', duration_str, flags=re.IGNORECASE)
        if len(parts) == 2:
            start_str, end_str = parts[0].strip(), parts[1].strip()
            if not start_str or not end_str:
                continue
                
            try:
                start_date = parser.parse(start_str, default=datetime.datetime(now.year, 1, 1))
                if end_str.lower() in ["present", "current", "till date", "today", "now"]:
                    end_date = now
                else:
                    end_date = parser.parse(end_str, default=datetime.datetime(now.year, 1, 1))
                
                months = (end_date.year - start_date.year) * 12 + (end_date.month - start_date.month)
                if months > 0:
                    total_months += months
            except Exception:
                pass
                
    return round(total_months / 12.0, 1)

# 1. TEXT EXTRACTION — HELPERS

def _clean_cid(text):
    """Clean (cid:NNN) tokens produced by unembedded fonts and map common ligatures."""
    if not text:
        return text
    replacements = [
        ("(cid:14)", "ffi"),
        ("(cid:11)", "ff"),
        ("(cid:12)", "fi"),
        ("(cid:13)", "fl"),
    ]
    for bad, good in replacements:
        text = text.replace(bad, good)
    return re.sub(r'\(cid:\d+\)', '', text)


def _fix_mojibake(text):
    """Fix Windows-1252 characters that were double-encoded as UTF-8 (mojibake).
    Applies before text is sent to the LLM so descriptions render cleanly.
    """
    if not text:
        return text
    replacements = [
        ('\u00e2\u20ac\u201c', '\u2013'),   # â€" → en-dash
        ('\u00e2\u20ac\u201d', '\u2014'),   # â€" → em-dash
        ('\u00e2\u20ac\u2122', '\u2019'),   # â€™ → right single quote / apostrophe
        ('\u00e2\u20ac\u0153', '\u201c'),   # â€œ → left double quote
        ('\u00e2\u20ac\x9d',   '\u201d'),   # â€  → right double quote
        ('\u00e2\u20ac\xa2',   '\u2022'),   # â€¢ → bullet
        ('\u00e2\u20ac\xa6',   '\u2026'),   # â€¦ → ellipsis
        ('\u00e2\u20ac\xb0',   '\u2030'),   # â€° → per mille
        # Literal string forms that survive the decode
        ('â\u20acâ\u20ac',    '\u2013'),
        ('â\u20ac™',          "'"),
        ('â\u20ac"',          '\u2013'),
    ]
    for bad, good in replacements:
        text = text.replace(bad, good)
    return text


def _detect_column_bands(page):
    """
    Detect multi-column layout by analysing where words START horizontally (x0).

    Algorithm:
    1. Collect x0 (left edge) of every word on the page.
    2. Sort and find the largest gap between consecutive x0 values.
    3. If that gap is wide enough (>= 8% of page width AND >= 40pt), treat
       it as a column gutter and split the page there.

    Returns:
        List of (x0, x1) crop bands, one per column, left-to-right.
        None if the page is single-column.
    """
    words = page.extract_words()
    if not words or len(words) < 6:
        return None

    page_width = page.width
    if page_width < 200:
        return None

    # Collect all word left-edge positions
    x0_values = sorted(set(round(w["x0"], 1) for w in words))

    if len(x0_values) < 4:
        return None

    # Find the largest gap between consecutive x0 values
    best_gap = 0
    best_gap_left = 0
    best_gap_right = 0

    for i in range(1, len(x0_values)):
        gap = x0_values[i] - x0_values[i - 1]
        if gap > best_gap:
            best_gap = gap
            best_gap_left = x0_values[i - 1]
            best_gap_right = x0_values[i]

    # Thresholds: gap must be meaningful relative to the page
    min_gap_abs = 40          # at least 40pt wide
    min_gap_pct = 0.08        # at least 8% of page width

    if best_gap < min_gap_abs or best_gap < page_width * min_gap_pct:
        return None

    # Split point is the midpoint of the gutter
    split_x = (best_gap_left + best_gap_right) / 2.0

    # Balance check: the smaller side must contain real column content,
    # not just margin annotations (dates, links, icons).
    # Rule: minor side needs ≥ 25 words AND those words must span ≥ 40%
    # of the page height (true columns run most of the page; scattered
    # annotations don't).
    total = len(words)
    left_count = sum(1 for w in words if w["x0"] < split_x)
    right_count = total - left_count

    if left_count <= right_count:
        minor_words = [w for w in words if w["x0"] < split_x]
    else:
        minor_words = [w for w in words if w["x0"] >= split_x]

    minor_count = len(minor_words)
    if minor_count < 25:
        return None

    y_vals = [w["top"] for w in minor_words]
    y_span = max(y_vals) - min(y_vals)
    if y_span < page.height * 0.40:
        return None

    return [(0, split_x), (split_x, page_width)]


def _chars_to_lines(chars):
    """
    Group characters into lines by Y-coordinate, preserving PDF stream order.
    Returns list of (first_x0, line_text) tuples.

    - Characters within 3pt vertically are considered the same line.
    - A space is inserted when the horizontal gap exceeds 2pt.
    - first_x0 is the x0 of the very first character in the line
      (used for column assignment in multi-column pages).
    """
    if not chars:
        return []

    lines_data = []
    curr_line = []
    curr_top = None
    prev_x1 = None
    first_x0 = None

    for c in chars:
        top = c.get("top", 0)
        x0 = c.get("x0", 0)
        x1 = c.get("x1", x0)
        text = c.get("text", "")
        size = c.get("size", 10.0)

        if curr_top is None or abs(top - curr_top) <= 3.0:
            # Same line — insert space if there is a horizontal gap
            if prev_x1 is not None and (x0 - prev_x1) > 0.15 * size:
                curr_line.append(" ")
            curr_line.append(text)
            curr_top = top
            prev_x1 = max(prev_x1, x1) if prev_x1 is not None else x1
            if first_x0 is None:
                first_x0 = x0
        else:
            # New line — flush previous
            lines_data.append((first_x0, "".join(curr_line)))
            curr_line = [text]
            curr_top = top
            prev_x1 = x1
            first_x0 = x0

    if curr_line:
        lines_data.append((first_x0, "".join(curr_line)))
    return lines_data


def _extract_page_text(page):
    """
    Smart per-page extractor:
    - Auto-detects multi-column layout via word-start positions.
    - For multi-column: extracts ALL characters in stream order from the full
      page, groups them into lines, and assigns each line to left/right column
      based on where its first character starts.  This avoids crop-based word
      truncation that occurs when words straddle the column boundary.
    - For single-column: uses stream-order extraction directly.
    - Cleans (cid:NNN) tokens and ligatures.
    """
    chars = getattr(page, "chars", None)
    if not chars:
        text = page.extract_text(x_tolerance=2, y_tolerance=3)
        return _clean_cid(text) if text else ""

    bands = _detect_column_bands(page)

    if bands is None:
        # Single-column — stream-order extraction
        lines_data = _chars_to_lines(chars)
        text = "\n".join(t for _, t in lines_data)
        return _clean_cid(text)

    # Multi-column — assign each line to its column based on first_x0
    split_x = bands[0][1]       # boundary between left and right columns
    lines_data = _chars_to_lines(chars)

    left_lines = [t for fx0, t in lines_data if fx0 < split_x]
    right_lines = [t for fx0, t in lines_data if fx0 >= split_x]

    combined = "\n".join(left_lines) + "\n" + "\n".join(right_lines)
    return _clean_cid(combined.strip())


# 1. TEXT EXTRACTION

def extract_text_preserving_layout(file_path, include_page_markers=False):
    """Extracts text from PDF or DOCX with auto multi-column support."""
    full_text = ""
    if file_path.lower().endswith('.docx') or file_path.lower().endswith('.doc'):
        try:
            import docx
            doc = docx.Document(file_path)
            for para in doc.paragraphs:
                if para.text.strip():
                    full_text += para.text + "\n"
            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join([cell.text.strip() for cell in row.cells if cell.text.strip()])
                    if row_text:
                        full_text += row_text + "\n"
        except Exception as e:
            print(f"Error reading DOCX: {e}")
            return ""
    else:
        try:
            with pdfplumber.open(file_path) as pdf:
                for page_number, page in enumerate(pdf.pages, start=1):
                    page_text = _extract_page_text(page)
                    if page_text:
                        if include_page_markers:
                            full_text += f"\n[PAGE {page_number}]\n"
                        full_text += page_text + "\n"
        except Exception as e:
            print(f"Error reading PDF: {e}")
            return ""
    return _fix_mojibake(full_text)

# 2. LONG-RESUME EVIDENCE PACKING + LLM EXTRACTION

_PAGE_MARKER_RE = re.compile(r"^\s*(?:\[PAGE\s+\d+(?:\s*\|\s*OCR)?\]|---\s*PAGE\s+\d+.*---)\s*$", re.I)
_EVIDENCE_SECTION_PATTERNS = (
    ("identity", re.compile(r"^(?:personal details?|contact(?: details?)?|profile|curriculum vitae|resume)\b", re.I)),
    ("education", re.compile(r"^(?:education(?:al)?|academic(?: qualifications?| background)?|qualifications?)\b", re.I)),
    ("experience", re.compile(r"^(?=.*\bexperience\b).*$", re.I)),
    ("publications", re.compile(r"^(?:(?:research|selected|list of)\s*(?:&\s*)?)?(?:publications?|research papers?|journal papers?)\b|^research\s*&\s*publications?\b", re.I)),
    ("research", re.compile(r"^(?:research (?:interests?|areas?|profile|projects?)|areas of interest|speciali[sz]ation)\b", re.I)),
    ("patents_grants", re.compile(r"^(?:patents?|grants?(?: and funding)?|funded projects?|consultancy|sponsored research)\b", re.I)),
    ("supervision", re.compile(r"^(?:ph\.?d\.? (?:guidance|supervision|scholars?)|research supervision)\b", re.I)),
    ("leadership", re.compile(r"^(?:administrative|leadership|academic service|positions? of responsibility)\b", re.I)),
    ("accreditation", re.compile(r"^(?:accreditation|nba|naac|iqac)\b", re.I)),
    ("professional", re.compile(r"^(?:professional memberships?|memberships?|certifications?|faculty development|fdps?|continuous? up[- ]skilling)\b", re.I)),
    ("skills", re.compile(r"^(?:technical )?skills?\b", re.I)),
)


def _section_name_for_heading(line: str):
    """Return a known section name only for short, heading-like lines."""
    candidate = re.sub(r"\s+", " ", str(line or "")).strip(" :-–—\t")
    if (
        not candidate
        or len(candidate) > 100
        or candidate.endswith(".")
        or candidate.startswith(("•", "▪", "●", "-", "*", "�"))
    ):
        return None
    # Combined headings are common in academic CVs.  Check publication first
    # so "Research & Publications" cannot be classified as generic research.
    if re.search(r"\bpublications?\b", candidate, re.I):
        return "publications"
    if re.search(r"\bexperience\b", candidate, re.I):
        return "experience"
    for section_name, pattern in _EVIDENCE_SECTION_PATTERNS:
        if pattern.match(candidate):
            return section_name
    return None


def _split_resume_sections(resume_text: str):
    """Segment a resume locally; no LLM tokens are spent locating sections."""
    sections = {"preamble": []}
    current = "preamble"
    for raw_line in str(resume_text or "").splitlines():
        line = raw_line.rstrip()
        if _PAGE_MARKER_RE.match(line):
            sections.setdefault(current, []).append(line)
            continue
        heading = _section_name_for_heading(line)
        if heading:
            current = heading
            sections.setdefault(current, []).append(line)
        else:
            sections.setdefault(current, []).append(line)
    return {key: "\n".join(lines).strip() for key, lines in sections.items() if any(line.strip() for line in lines)}


_MONTH_RANGE_RE = re.compile(
    r"(?P<start>(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s*(?:19|20)\d{2})"
    r"\s*(?:[-–—]|\ufffd|to)\s*"
    r"(?P<end>present|current|ongoing|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s*(?:19|20)\d{2})",
    re.IGNORECASE,
)
_NUMERIC_DATE_RANGE_RE = re.compile(
    r"(?P<start>\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*(?:19|20)\d{2})"
    r"\s*(?:[-–—]|\ufffd|to)\s*"
    r"(?P<end>till\s+date|present|current|ongoing|\d{1,2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*(?:19|20)\d{2})",
    re.IGNORECASE,
)
_YEAR_MONTH_RANGE_RE = re.compile(
    r"(?P<start>(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s*(?:19|20)\d{2})"
    r"\s*(?:[-–—]|\ufffd|to)\s*(?P<end>(?:19|20)\d{2}|present|current|ongoing)",
    re.IGNORECASE,
)
_EMPLOYMENT_ROLE_RE = re.compile(
    r"\b(?:professor|lecturer|dean|hod|head of department|faculty|research fellow|post[- ]?doctoral|scientist|engineer|project trainee|ph\.?d\.?)\b",
    re.IGNORECASE,
)
_EMPLOYMENT_DESIGNATION_LINE_RE = re.compile(
    r"^\s*(?:\d+(?:\s*[.)])?\s*)?(?:(?:sr\.?|senior)\s+)?(?:(?:assistant|associate|asst\.?|visiting|adjunct)\s+)?"
    r"(?:prof(?:essor)?\.?|lecturer|(?:deputy\s+)?dean|hod\b|head of department|faculty|research fellow|"
    r"post[- ]?doctoral(?: fellow)?|scientist|engineer|project trainee|full time phd|ph\.?d\.?)\b",
    re.IGNORECASE,
)
_EMPLOYER_CUE_RE = re.compile(
    r"\b(?:university|college|institute|institution|school|technology|technologies|"
    r"engineering|hospital|laborator(?:y|ies)|centre|center|wipro|limited|ltd\.?|pvt\.?)\b",
    re.IGNORECASE,
)


def _canonical_resume_date(value: str):
    """Convert an explicit month/year to the JSON date format without guessing."""
    value = re.sub(r"\s*([./-])\s*", r"\1", str(value or "").strip())
    if value.lower() in {"present", "current", "ongoing", "till date"}:
        return "Present"
    numeric = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.]((?:19|20)\d{2})", value)
    if numeric:
        # Indian faculty CVs conventionally write numeric dates as DD-MM-YYYY.
        return f"{numeric.group(3)}-{int(numeric.group(2)):02d}"
    parsed = _parse_date(value, datetime.datetime.now())
    return parsed.strftime("%Y-%m") if parsed else value


def _find_employment_date_range(text: str):
    """Return the first explicit start/end pair from a compact role window."""
    compact = re.sub(r"\s+", " ", str(text or ""))
    # PDF table extraction can split a numeric date at a line break, e.g.
    # ``22-\n05-2023``.  The whitespace clean-up above makes that parseable.
    for pattern in (_MONTH_RANGE_RE, _NUMERIC_DATE_RANGE_RE, _YEAR_MONTH_RANGE_RE):
        match = pattern.search(compact)
        if match:
            return match.group("start"), match.group("end")
    return None


def _find_employment_date_ranges(text: str):
    """Return every explicit date pair in reading order from an employment row."""
    compact = re.sub(r"\s+", " ", str(text or ""))
    matches = []
    for pattern in (_MONTH_RANGE_RE, _NUMERIC_DATE_RANGE_RE, _YEAR_MONTH_RANGE_RE):
        for match in pattern.finditer(compact):
            matches.append((match.start(), match.group("start"), match.group("end")))
    return [(start, end) for _, start, end in sorted(matches)]


def _normalise_designation(line: str):
    designation = re.sub(r"^\s*\d+\s*[.)]\s*", "", str(line or ""))
    designation = re.split(r"\b(?:from|since)\b", designation, maxsplit=1, flags=re.IGNORECASE)[0]
    for pattern in (_MONTH_RANGE_RE, _NUMERIC_DATE_RANGE_RE, _YEAR_MONTH_RANGE_RE):
        match = pattern.search(designation)
        if match:
            designation = designation[:match.start()]
            break
    designation = re.sub(r"\s+", " ", designation).strip(" |:-–—\ufffd")
    return designation


def _organisation_from_employment_window(lines, designation_index: int):
    """Recover a table-cell employer while ignoring dates, durations and labels."""
    current_line = re.sub(r"\s+", " ", lines[designation_index]).strip()
    for pattern in (_MONTH_RANGE_RE, _NUMERIC_DATE_RANGE_RE, _YEAR_MONTH_RANGE_RE):
        match = pattern.search(current_line)
        if match:
            trailing = re.sub(r"\s+\d+\s+years?(?:\s+\d+\s+months?)?\s*$", "", current_line[match.end():], flags=re.I)
            trailing = trailing.strip(" ,;|-")
            if _EMPLOYER_CUE_RE.search(trailing):
                return re.sub(r"\s+", " ", trailing).strip(" ,;|")
    candidates = []
    for offset, raw_line in enumerate(lines[designation_index + 1:designation_index + 9], start=1):
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line or _PAGE_MARKER_RE.match(line):
            continue
        if re.fullmatch(r"\d+\s*\|?\s*p\s*a\s*g\s*e", line, re.I):
            continue
        if offset > 1 and _EMPLOYMENT_DESIGNATION_LINE_RE.match(line):
            break
        if re.match(r"^(?:roles? and responsibilities|designation|employer|from|to|total|no\.?|experience)\b", line, re.I):
            continue
        # A table cell can split a date range across lines.  Those fragments
        # are not employer names (for example, "05-2023 to current").
        if re.search(r"(?:\d{1,2}[-/.]){0,2}(?:19|20)\d{2}|\b(?:19|20)\d{2}\s+to\b|\bto\s+\d{1,2}[-/.]", line, re.I):
            continue
        if _find_employment_date_range(line) or re.fullmatch(r"(?:current|\d+\s+years?(?:\s+\d+\s+months?)?|\d+\s+months?).*", line, re.I):
            continue
        candidates.append(line)
        if _EMPLOYER_CUE_RE.search(line):
            # A wrapped employer may start on the preceding line, for example
            # "Savitribai Phule Women's" + "Engineering College".
            if len(candidates) > 1:
                candidates = candidates[-2:]
            # A narrow table column often wraps the institute name across the
            # next one or two lines.  Retain only those continuations, not a
            # whole responsibility list.
            for continuation in lines[designation_index + offset + 1:designation_index + offset + 3]:
                continuation = re.sub(r"\s+", " ", continuation).strip()
                if (
                    not continuation
                    or _PAGE_MARKER_RE.match(continuation)
                    or continuation.startswith(("•", "▪", "●", "-", "*", "�"))
                    or _EMPLOYMENT_DESIGNATION_LINE_RE.match(continuation)
                    or _find_employment_date_range(continuation)
                    or re.match(r"^(?:roles? and responsibilities|current|\d+\s+(?:years?|months?))\b", continuation, re.I)
                ):
                    break
                candidates.append(continuation)
            break
    return re.sub(r"\s+", " ", " ".join(candidates)).strip(" ,;|") if any(
        _EMPLOYER_CUE_RE.search(candidate) for candidate in candidates
    ) else ""


def _local_employment_records(resume_text: str):
    """Extract one compact factual record per dated employment entry.

    Bullet points frequently dominate long academic CVs.  The role, institute,
    and dates are sufficient for the extraction model and preserve every
    employer without spending tokens on repeated duty descriptions.
    """
    lines = [re.sub(r"\s+", " ", line).strip() for line in str(resume_text or "").splitlines()]
    records = []
    for index, line in enumerate(lines):
        if not _EMPLOYMENT_DESIGNATION_LINE_RE.match(line):
            continue
        window_lines = [line]
        for next_line in lines[index + 1:index + 9]:
            if _EMPLOYMENT_DESIGNATION_LINE_RE.match(next_line):
                break
            if next_line and not _PAGE_MARKER_RE.match(next_line):
                window_lines.append(next_line)
        window = " ".join(window_lines)
        date_ranges = _find_employment_date_ranges(window)
        if not date_ranges:
            continue
        date_range = date_ranges[0]
        # A table can list consecutive contracts for the same designation in
        # one row.  Treat that as one employment record only when each gap is
        # at most about three months; otherwise retain the first explicit row.
        if len(date_ranges) > 1:
            parsed_ranges = [
                (_parse_date(start, datetime.datetime.now()), _parse_date(end, datetime.datetime.now()))
                for start, end in date_ranges
            ]
            if all(start and end for start, end in parsed_ranges) and all(
                (parsed_ranges[position + 1][0] - parsed_ranges[position][1]).days <= 100
                for position in range(len(parsed_ranges) - 1)
            ):
                date_range = (date_ranges[0][0], date_ranges[-1][1])
        designation = _normalise_designation(line)
        if not designation:
            continue
        organization = _organisation_from_employment_window(lines, index)
        highlights = []
        for next_line in lines[index + 1:index + 7]:
            if _EMPLOYMENT_DESIGNATION_LINE_RE.match(next_line):
                break
            if not next_line or _PAGE_MARKER_RE.match(next_line):
                continue
            if next_line.startswith(("•", "▪", "●", "-", "*", "�")):
                if len(highlights) < 1:
                    highlights.append(next_line.lstrip("•▪●-* �").strip())
                continue
        lowered = designation.lower()
        entry_type = "Research" if any(term in lowered for term in ("research fellow", "post-doctoral", "postdoctoral", "scientist", "phd")) else (
            "Industry" if any(term in lowered for term in ("engineer", "trainee")) else "Teaching"
        )
        records.append({
            "designation": designation,
            "organization": organization or "Not Mentioned",
            "type": entry_type,
            "start": _canonical_resume_date(date_range[0]),
            "end": _canonical_resume_date(date_range[1]),
            "highlight": highlights[0] if highlights else "",
        })

    unique_records = []
    seen = set()
    for record in records:
        key = tuple(record[field].casefold() for field in ("designation", "organization", "start", "end"))
        if key not in seen:
            seen.add(key)
            unique_records.append(record)
    return unique_records


def _employment_evidence_digest(resume_text: str, fallback_section: str):
    records = _local_employment_records(resume_text)
    if not records:
        return _compact_evidence(fallback_section, 11_000)
    lines = [
        "LOCAL EMPLOYMENT RECORDS (copy every record into experience_entries; dates and employer names come from the complete resume):"
    ]
    for number, record in enumerate(records, start=1):
        line = (
            f"{number}. designation: {record['designation']} | organization: {record['organization']} | "
            f"type: {record['type']} | start: {record['start']} | end: {record['end']}"
        )
        if record["highlight"]:
            line += f" | one stated responsibility: {record['highlight'][:220]}"
        lines.append(line)
    return "\n".join(lines)


def _compact_evidence(text: str, limit: int):
    """Keep both ends of an oversized section so recent and older roles survive."""
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    head = round(limit * 0.72)
    tail = limit - head
    return (
        text[:head].rstrip()
        + "\n[... remaining records retained locally for deterministic reconciliation ...]\n"
        + text[-tail:].lstrip()
    )


def _publication_evidence_digest(resume_text: str, publication_section: str):
    """Create a compact factual digest; full publication text stays local."""
    entries = _publication_entries_from_text(resume_text) or []
    indexed = sum(1 for entry in entries if entry.get("indexed"))
    explicit_indexed = _explicit_indexed_publication_count(resume_text)
    summary_counts = _explicit_publication_summary_counts(resume_text)
    sample_records = []
    for entry in entries:
        record = re.sub(r"\s+", " ", str(entry.get("title") or "")).strip()
        # Publication identifiers and venue fields are not needed in the output
        # schema. Keep only a short text excerpt for research-area extraction.
        record = re.sub(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", "[identifier omitted]", record, flags=re.I)
        years = re.findall(r"\b(?:19|20)\d{2}\b", record)
        year = years[-1] if years else "year not stated"
        if record:
            sample_records.append(f"- {year}; indexed={bool(entry.get('indexed'))}; {record[:180]}")

    digest = [
        "LOCAL PUBLICATION COUNTS (computed from the complete resume; use these counts unless a clearer explicit claim conflicts):",
        f"- publication records detected: {len(entries)}",
        f"- indexed journal records detected: {indexed}",
        f"- explicitly declared indexed-publication count: {explicit_indexed or 'not stated'}",
        f"- explicit publication summary total: {summary_counts['total_publications'] or 'not stated'}",
        f"- explicit indexed journal summary: {summary_counts['total_indexed_publications'] or 'not stated'}",
    ]
    if sample_records:
        digest.append("PUBLICATION RECORD DIGEST (for research-area and post-Ph.D. interpretation only):")
        digest.extend(sample_records)
    elif publication_section:
        digest.append("PUBLICATION SECTION EXCERPT:")
        digest.append(_compact_evidence(publication_section, 2200))
    return "\n".join(digest)


def build_long_resume_evidence_pack(resume_text: str, max_chars: int = 26_000) -> str:
    """Build a section-aware, accuracy-first input for long-resume extraction.

    Education and employment evidence are retained before narrative or skills
    text. Publication totals are calculated locally from the entire source, so
    an unusually long citation list cannot crowd out AICTE-critical facts.
    """
    sections = _split_resume_sections(resume_text)
    publication_section = sections.get("publications", "")
    section_order = (
        ("Resume opening / identity", "preamble", 3000),
        ("Identity and profile", "identity", 2500),
        ("Education and qualifications", "education", 5000),
        ("Employment and experience", "experience", 11_000),
        ("Research interests and projects", "research", 3000),
        ("Patents, grants and consultancy", "patents_grants", 3500),
        ("Ph.D. supervision", "supervision", 2500),
        ("Administrative and leadership roles", "leadership", 2500),
        ("Accreditation and quality assurance", "accreditation", 2000),
        ("Professional development", "professional", 2500),
        ("Technical skills", "skills", 2000),
    )
    pack_parts = [
        "RESUME EVIDENCE PACK — created locally from the complete resume.",
        "Section text below is verbatim or locally compacted. Do not infer facts absent from it.",
    ]
    remaining = max_chars - sum(len(part) + 2 for part in pack_parts)

    for label, key, section_limit in section_order:
        section_text = sections.get(key, "")
        if not section_text or remaining <= 0:
            continue
        if key == "experience":
            section_text = _employment_evidence_digest(resume_text, section_text)
        block = f"[{label}]\n{_compact_evidence(section_text, section_limit)}"
        if len(block) > remaining:
            block = f"[{label}]\n{_compact_evidence(section_text, max(500, remaining - len(label) - 4))}"
        pack_parts.append(block)
        remaining -= len(block) + 2

    publication_block = _publication_evidence_digest(resume_text, publication_section)
    if remaining > 600:
        block = f"[Publication evidence]\n{_compact_evidence(publication_block, min(7000, remaining - 24))}"
        pack_parts.append(block)

    # If no recognised heading exists, preserve a balanced compact version of
    # the original rather than returning an empty or misleading evidence pack.
    if len(pack_parts) == 2:
        pack_parts.append("[Resume text]\n" + _compact_evidence(resume_text, max_chars - 250))
    return "\n\n".join(pack_parts)[:max_chars]


def _prepare_resume_text_for_llm(resume_text: str) -> tuple[str, bool]:
    """Use full text for normal resumes and a local evidence pack for long ones."""
    direct_limit = 24_000
    if len(resume_text) <= direct_limit:
        return resume_text, False

    evidence_pack = build_long_resume_evidence_pack(resume_text)
    print(
        f"Long resume ({len(resume_text)} chars): evidence-packed to "
        f"{len(evidence_pack)} chars without an extra LLM summarization call."
    )
    return evidence_pack, True


def extract_resume_json(resume_text, model="qwen/qwen3-32b"):
    """
    Sends the resume text to the LLM using the T.C.R.A.F.T. prompt and returns
    a structured JSON dictionary.

    For long resumes the text is smart-trimmed in a single pass (no extra LLM
    call).  The original full text is always kept for the post-processing regex
    passes (publication counting, experience reconciliation) that run locally.
    """
    OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
    current_year = datetime.date.today().year
    current_month = datetime.date.today().strftime("%B")

    # Always keep the original full text for local post-processing (publication
    # regex counting, experience date reconciliation).  Only the text that goes
    # to the LLM may be trimmed.
    source_resume_text = resume_text
    llm_resume_text, was_trimmed = _prepare_resume_text_for_llm(source_resume_text)

    if was_trimmed:
        print(f"Resume text prepared for LLM: {len(llm_resume_text)} chars "
              f"(original: {len(source_resume_text)} chars). Single-pass extraction.")

    start = time.perf_counter()

    system_prompt = f"""
    T.C.R.A.F.T. INSTRUCTION FOR ACADEMIC & FACULTY RESUME EXTRACTION

    T - TASK:
    You are a faculty-resume EXTRACTION engine. Copy structured facts from the resume into the JSON schema below.
    You are NOT an evaluator: do NOT judge AICTE eligibility, do NOT recommend a post, do NOT add up years of experience. Downstream Python code does that.
    Never infer or fabricate. If a text field is absent write "Not Mentioned"; if a numeric field is absent write 0.

    C - CONTEXT:
    Evaluation Date: {current_month} {current_year}

    R - ROLE: Faculty Resume Data Extraction Specialist.
    A - AUDIENCE: A deterministic rule engine. Its input must be exact and machine-readable.
    F - FORMAT: Output ONLY a raw valid JSON object. No markdown, no preamble.

    T - RULES:
    1. contact_number / email_id: "Not Mentioned" if absent.
    2. total_publications, total_indexed_publications, scopus_post_phd_publications, phd_guidance_count, phd_guidance_ongoing, h_index, citation_count MUST be plain integers, never text (write 2, not "2 awarded").
    3. total_publications and total_indexed_publications may have LOCAL PUBLICATION COUNTS in the evidence pack. Copy those computed counts unless an explicit count in the resume is clearer. Do not output publication-by-publication records, DOI values, or journal-title fields.
    4. scopus_post_phd_publications = the subset published AFTER the Ph.D. was awarded. 0 if the Ph.D. is not completed.
    5. experience_entries: ONE object per position held (a promotion inside the same institute = a separate entry).
    - start / end: "YYYY-MM" (or "YYYY" if no month is given); end = "Present" if current.
    - type: "Teaching" (faculty roles), "Research" (research fellow / post-doc / scientist) or "Industry" (everything else).
    - designation: exactly as written (e.g. "Associate Professor").
    - Do NOT calculate durations or totals.
    6. class_obtained: copy as written (First Class / Distinction / 8.2 CGPA / 68%). phd.completion_year = year the Ph.D. was AWARDED, or "Ongoing" if pursuing.
    7. phd_guidance_count = Ph.D. scholars already AWARDED under this candidate. phd_guidance_ongoing = currently supervised.
    8. research_areas: 3-10 short atomic terms (1-3 words) from the Ph.D. topic, stated specialization and publication topics (e.g. "Machine Learning", "VLSI").
    9. HOD / Dean / COE / TPO / Director roles go into administrative_leadership_roles.
    RESEARCH AREA RULE:

    Only include a research area if it is explicitly supported by:
    1. Research Interests / Research Areas section
    2. Ph.D. topic
    3. Publication title/topic
    4. Explicit specialization statement

    Do NOT infer "Artificial Intelligence", "Machine Learning",
    "Data Science", "Cyber Security", etc. from general technical skills,
    coursework, or broad job responsibilities.

    OUTPUT SCHEMA (return strictly this JSON object):
    {{
    "candidate_name": "Full Name or 'Not Mentioned'",
    "contact_number": "Phone or 'Not Mentioned'",
    "email_id": "Email or 'Not Mentioned'",
    "qualification": {{
        "ug":  {{"degree": "B.E. / B.Tech / B.S. / B.Sc / None", "branch": "", "university": "", "passing_year": "Year or 'Not Mentioned'", "class_obtained": ""}},
        "pg":  {{"degree": "M.E. / M.Tech / M.S. / M.Sc / MCA / None", "branch": "", "university": "", "passing_year": "Year / Ongoing / 'Not Mentioned'", "class_obtained": ""}},
        "phd": {{"status": "Completed / Pursuing / None", "discipline": "", "university": "", "completion_year": "Year / Ongoing / 'Not Mentioned'"}},
        "formatted_string": "UG: ... | PG: ... | Ph.D.: ..."
    }},
    "total_indexed_publications": 0,
    "total_publications": 0,
    "scopus_post_phd_publications": 0,
    "scopus_publication_details": "Short description of publications",
    "patents": "Filed / Published / Granted details or 'Nil'",
    "grants_funding": "Agency + amount or 'Nil'",
    "experience_entries": [
        {{"designation": "", "organization": "", "type": "Teaching / Research / Industry", "start": "YYYY-MM", "end": "YYYY-MM or Present"}}
    ],
    "declared_experience_years": {{"total_years": 0, "teaching_years": 0, "industrial_years": 0}},
    "previous_employers": [],
    "research_areas": [],
    "extra_academic_fields": {{
        "core_domain_specialization": "AI/ML, Cyber Security, VLSI, ...",
        "h_index": 0,
        "citation_count": 0,
        "h_index_citations": "text as written or 'Not Mentioned'",
        "phd_guidance_count": 0,
        "phd_guidance_ongoing": 0,
        "accreditation_experience": "NBA SAR / NAAC / IQAC work or 'Not Mentioned'",
        "administrative_leadership_roles": "HOD / Dean / COE / TPO or 'Not Mentioned'",
        "professional_memberships_upskilling": "IEEE / ACM / ISTE / NPTEL / FDPs or 'Not Mentioned'",
        "sponsored_grants_consultancy": "DST / SERB / AICTE / industry or 'Not Mentioned'"
    }},
    "Skills": {{"Programming Languages": [], "Tools": [], "Technologies": []}}
    }}
    """

    user_content = (
        "Extract this academic resume according to T.C.R.A.F.T. instructions. "
        "Return ONLY valid JSON. If the input is a RESUME EVIDENCE PACK, it was "
        "selected locally from the full resume; do not treat omitted narrative as "
        "evidence that a fact is absent.\n\n"
        f"{llm_resume_text}"
    )

    parsed_json = provider_manager.execute_with_fallback(system_prompt, user_content)

    if parsed_json and isinstance(parsed_json, dict):
        metadata = parsed_json.setdefault("_llm_metadata", {})
        metadata["source_characters"] = len(source_resume_text)
        metadata["llm_input_characters"] = len(llm_resume_text)
        metadata["input_strategy"] = "evidence_pack" if was_trimmed else "full_resume"
        tokens_used = parsed_json.get("_llm_metadata", {}).get("total_tokens", 0)
        print(f"\n==============================================")
        print(f"Tokens consumed for Resume Extraction: {tokens_used}")
        print(f"==============================================\n")

    # Always normalize against the FULL original text so that the regex-based
    # publication counter and experience reconciler see every page.
    return normalize_extracted_resume(parsed_json, source_resume_text)

# 3. MAIN RUNNER

def process_resume(file_path):
    print(f"Reading file: {file_path}...")
    
    full_text = extract_text_preserving_layout(file_path)
    if not full_text:
        print("Empty or unreadable file")
        return
    # print("text", full_text)
    print("Extracting data via LLM...")
    # extracted_data = "meet"
    extracted_data = extract_resume_json(full_text)
    
    if extracted_data:
        print("\n--- EXTRACTION RESULT ---")
        # print(json.dumps(extracted_data, indent=4, ensure_ascii=False))
        
        # Generate the PDF (Uncomment when ready)
        # candidate_name = extracted_data.get("Name", "Unknown")
        # pdf_name = candidate_name.replace(" ", "_") + "_NcircleCV.pdf"
        # generate_resume_pdf(extracted_data, pdf_name)
        # print(f"Generated PDF: {pdf_name}")

if __name__ == "__main__":
    resume_paths = [
        # "./Resumes/2pg2.pdf",
        # "./Resumes/1quarter.pdf",
        # "./Resumes/03_Data_Scientist_Rahul_Mehta.pdf",
        # "./Resumes/Aman_Babu_s_Resume__Copy_ (1).pdf",
        # "./Resumes/civil.pdf",
        # "./Resumes/icons_resume.pdf",
        # "./Resumes/1manyinfo2.pdf",
        # "./Resumes/1_2cols_pic.pdf",
        # "./Resumes/1_page_many_info.pdf",
        # "./Resumes/3_page.pdf",
    ]

    for pdf_path in resume_paths:
        process_resume(pdf_path)
