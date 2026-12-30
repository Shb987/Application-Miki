import json
import logging
import re
import time
from collections import OrderedDict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.core.database import db

logger = logging.getLogger(__name__)

_PROBABLE_FILE = Path(__file__).resolve().parents[1] / "data" / "probable_questions.json"
_STOPWORDS = frozenset(
    {
        "a", "an", "the", "is", "are", "was", "were", "am", "be", "been",
        "do", "does", "did", "what", "which", "who", "whom", "whose", "when",
        "where", "why", "how", "can", "could", "would", "should", "will",
        "tell", "me", "about", "please", "give", "of", "in", "on", "at",
        "to", "for", "from", "with", "by", "and", "or", "it", "this", "that",
    }
)
_REALTIME_KEYWORDS = (
    "current", "today", "latest", "now", "recent", "yesterday", "tomorrow",
    "this year", "this week", "news", "weather", "score", "live", "price",
    "2025", "2026", "2027", "incumbent", "present",
)
_PUNCT_RE = re.compile(r"[^\w\s]")
_SPACE_RE = re.compile(r"\s+")
_MICKEY_RE = re.compile(r"\bmickey(?!\s+mouse)\b", re.IGNORECASE)

# In-memory compiled probable Q&A index (reloaded only when file mtime changes)
_compiled_entries: List[Dict[str, Any]] = []
_exact_lookup: Dict[str, Dict[str, Any]] = {}
_loaded_mtime: float = 0.0

# Bounded in-memory QA answer cache (avoids repeated MongoDB/OpenAI work)
_QA_CACHE_MAX = 500
_QA_CACHE_TTL_S = 1800.0
_qa_cache: OrderedDict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = OrderedDict()

# Bounded in-memory textbook chapter cache (avoids fetching all chapters on every turn)
_CHAPTER_CACHE_TTL_S = 120.0
_chapter_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}

# Bounded in-memory TTS audio cache for repeated short/probable spoken responses
_TTS_CACHE_MAX = 80
_tts_cache: OrderedDict[Tuple[str, str], bytes] = OrderedDict()


def normalize_query_text(text: str) -> str:
    """Normalize text for fast exact and fuzzy matching."""
    if not text:
        return ""
    cleaned = _MICKEY_RE.sub("miki", text.strip().lower())
    cleaned = _PUNCT_RE.sub(" ", cleaned)
    return _SPACE_RE.sub(" ", cleaned).strip()


def _meaningful_tokens(norm_text: str) -> frozenset[str]:
    if not norm_text:
        return frozenset()
    tokens = [t for t in norm_text.split() if t not in _STOPWORDS and len(t) > 1]
    return frozenset(tokens)


def is_time_sensitive_query(text: str) -> bool:
    """Return True if query asks for live/current-affairs information that shouldn't use static cache."""
    low = (text or "").lower()
    if any(kw in low for kw in _REALTIME_KEYWORDS):
        # Allow static MIKI identity even if phrased with 'now' or 'today'
        if "miki" in low or "mickey" in low:
            return False
        return True
    return False


def _class_matches(entry_class: str, student_class: Optional[str]) -> bool:
    ec = (entry_class or "all").strip().lower()
    if ec == "all" or not student_class:
        return True
    try:
        sc = int(str(student_class).strip())
    except Exception:
        return True
    if "-" in ec:
        parts = ec.split("-", 1)
        try:
            return int(parts[0]) <= sc <= int(parts[1])
        except Exception:
            return True
    try:
        return int(ec) == sc
    except Exception:
        return True


def _load_probable_questions() -> None:
    global _compiled_entries, _exact_lookup, _loaded_mtime
    if not _PROBABLE_FILE.exists():
        _compiled_entries = []
        _exact_lookup = {}
        return

    try:
        mtime = _PROBABLE_FILE.stat().st_mtime
        if mtime == _loaded_mtime and _compiled_entries:
            return
        raw = json.loads(_PROBABLE_FILE.read_text(encoding="utf-8"))
        entries = raw.get("entries", []) if isinstance(raw, dict) else []
    except Exception as exc:
        logger.warning("Failed to load probable_questions.json: %s", exc)
        return

    compiled: List[Dict[str, Any]] = []
    exact_map: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("answer"):
            continue
        norm_questions: List[Tuple[str, frozenset[str]]] = []
        for q in entry.get("questions") or []:
            nq = normalize_query_text(str(q))
            if nq:
                norm_questions.append((nq, _meaningful_tokens(nq)))
                exact_map.setdefault(nq, entry)
        norm_keywords = [
            normalize_query_text(str(kw))
            for kw in (entry.get("keywords") or [])
            if normalize_query_text(str(kw))
        ]
        compiled.append(
            {
                "entry": entry,
                "norm_questions": norm_questions,
                "norm_keywords": norm_keywords,
            }
        )

    _compiled_entries = compiled
    _exact_lookup = exact_map
    _loaded_mtime = mtime


def match_probable_question(
    query: str,
    student_class: Optional[str] = None,
    subject: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Match a student query against local probable_questions.json with strict precision.
    Returns metadata + answer dict on confident match, or None so unrelated queries
    proceed to RAG / OpenAI.
    """
    _load_probable_questions()
    norm_q = normalize_query_text(query)
    if not norm_q:
        return None

    # Skip static probable answers for time-sensitive queries (except MIKI identity)
    if is_time_sensitive_query(norm_q):
        return None

    # 1. O(1) exact match
    exact_entry = _exact_lookup.get(norm_q)
    if exact_entry and _class_matches(exact_entry.get("class", "all"), student_class):
        return {
            "id": exact_entry.get("id"),
            "answer": exact_entry["answer"],
            "category": exact_entry.get("category", "probable"),
            "subject": exact_entry.get("subject", "General"),
            "topic": exact_entry.get("topic", ""),
            "score": 1.0,
            "source": "PROBABLE_QA",
        }

    q_tokens = _meaningful_tokens(norm_q)
    q_word_count = len(norm_q.split())
    best_score = 0.0
    best_entry: Optional[Dict[str, Any]] = None

    for item in _compiled_entries:
        entry = item["entry"]
        if not _class_matches(entry.get("class", "all"), student_class):
            continue

        category = entry.get("category", "")
        # Short 1-3 word utterances only match greetings/identity with high similarity
        if q_word_count <= 3 and category not in ("greeting", "identity"):
            # Allow exact keyword match only if the query contains the exact multi-word phrase
            has_exact_kw = any(
                len(kw.split()) >= 2 and kw in norm_q for kw in item["norm_keywords"]
            )
            if not has_exact_kw:
                continue

        entry_best = 0.0
        for var_norm, var_tokens in item["norm_questions"]:
            seq_sim = SequenceMatcher(None, norm_q, var_norm).ratio()
            token_overlap = 0.0
            if q_tokens and var_tokens:
                inter = len(q_tokens & var_tokens)
                union = len(q_tokens | var_tokens)
                token_overlap = inter / union if union else 0.0

            kw_hit = any(kw in norm_q for kw in item["norm_keywords"])
            combined = seq_sim
            if kw_hit and token_overlap >= 0.55:
                combined = max(combined, 0.55 * seq_sim + 0.45 * token_overlap + 0.12)
            elif token_overlap >= 0.75:
                combined = max(combined, 0.5 * seq_sim + 0.5 * token_overlap)

            if subject and entry.get("subject", "").lower() == subject.lower():
                combined += 0.02

            if combined > entry_best:
                entry_best = combined

        threshold = 0.90 if category == "greeting" else 0.84
        if entry_best >= threshold and entry_best > best_score:
            best_score = entry_best
            best_entry = entry

    if not best_entry:
        return None

    return {
        "id": best_entry.get("id"),
        "answer": best_entry["answer"],
        "category": best_entry.get("category", "probable"),
        "subject": best_entry.get("subject", "General"),
        "topic": best_entry.get("topic", ""),
        "score": round(min(best_score, 1.0), 3),
        "source": "PROBABLE_QA",
    }


def _cache_bucket(student_class: Optional[str]) -> str:
    try:
        c = int(str(student_class or "8").strip())
        if c <= 5:
            return "primary"
        if c <= 10:
            return "high"
        return "senior"
    except Exception:
        return "general"


def get_cached_qa_answer(query: str, student_class: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Retrieve a cached verified answer if present and not expired."""
    if is_time_sensitive_query(query):
        return None
    norm_q = normalize_query_text(query)
    if not norm_q:
        return None
    key = (_cache_bucket(student_class), norm_q)
    cached = _qa_cache.get(key)
    if not cached:
        return None
    ts, payload = cached
    if (time.monotonic() - ts) > _QA_CACHE_TTL_S:
        _qa_cache.pop(key, None)
        return None
    _qa_cache.move_to_end(key)
    return payload


def set_cached_qa_answer(query: str, student_class: Optional[str], answer: str, source: str) -> None:
    """Store a verified non-time-sensitive answer in the bounded in-memory QA cache."""
    if not answer or is_time_sensitive_query(query):
        return
    norm_q = normalize_query_text(query)
    if not norm_q or len(norm_q) > 250:
        return
    key = (_cache_bucket(student_class), norm_q)
    _qa_cache[key] = (
        time.monotonic(),
        {"answer": answer, "source": source},
    )
    _qa_cache.move_to_end(key)
    while len(_qa_cache) > _QA_CACHE_MAX:
        _qa_cache.popitem(last=False)


async def lookup_qa_feed(
    query: str,
    student_class: Optional[str] = None,
    subject: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Fast local QA lookup order:
    1. probable_questions.json (exact + strict fuzzy/keyword match)
    2. In-memory QA feed cache (previously answered non-time-sensitive queries)
    """
    probable = match_probable_question(query, student_class=student_class, subject=subject)
    if probable:
        return probable

    cached = get_cached_qa_answer(query, student_class=student_class)
    if cached:
        return {
            "answer": cached["answer"],
            "source": f"{cached.get('source', 'QA_CACHE')} (CACHED)",
            "category": "cached",
        }
    return None


async def get_cached_textbook_chapters(
    student_class: str,
    limit: int = 500,
    db_conn: Any = None,
) -> List[Dict[str, Any]]:
    """
    Fetch textbook chapters for a class with minimal MongoDB projection and short TTL cache
    to eliminate repeated full-collection queries across consecutive turns.
    """
    target_db = db_conn if db_conn is not None else db
    key = f"{id(target_db)}:{student_class or ''}"
    now = time.monotonic()
    cached = _chapter_cache.get(key)
    if cached and (now - cached[0]) <= _CHAPTER_CACHE_TTL_S:
        return cached[1]

    projection = {
        "_id": 0,
        "chapter_title": 1,
        "subject": 1,
        "content": 1,
        "vector": 1,
        "passage_index": 1,
    }
    cursor = target_db.textbook_chapters.find({"standard": str(student_class or "")}, projection)
    if hasattr(cursor, "limit"):
        cursor = cursor.limit(limit)
    chapters = await cursor.to_list(length=limit)
    _chapter_cache[key] = (now, chapters)
    return chapters


def get_cached_tts_audio(text: str, voice: str = "coral") -> Optional[bytes]:
    key = (voice, (text or "").strip())
    audio = _tts_cache.get(key)
    if audio is not None:
        _tts_cache.move_to_end(key)
    return audio


def set_cached_tts_audio(text: str, audio_bytes: bytes, voice: str = "coral") -> None:
    clean = (text or "").strip()
    if not clean or not audio_bytes or len(clean) > 600:
        return
    key = (voice, clean)
    _tts_cache[key] = audio_bytes
    _tts_cache.move_to_end(key)
    while len(_tts_cache) > _TTS_CACHE_MAX:
        _tts_cache.popitem(last=False)
import json
import logging
import re
import time
from collections import OrderedDict
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_PROBABLE_FILE = Path(__file__).resolve().parents[1] / "data" / "probable_questions.json"
_STOPWORDS = frozenset(
    {
        "a", "an", "the", "is", "are", "was", "were", "am", "be", "been",
        "do", "does", "did", "what", "which", "who", "whom", "whose", "when",
        "where", "why", "how", "can", "could", "would", "should", "will",
        "tell", "me", "about", "please", "give", "of", "in", "on", "at",
        "to", "for", "from", "with", "by", "and", "or", "it", "this", "that",
    }
)
_REALTIME_KEYWORDS = (
    "current", "today", "latest", "now", "recent", "yesterday", "tomorrow",
    "this year", "this week", "news", "weather", "score", "live", "price",
    "2025", "2026", "2027", "incumbent", "present",
)
_PUNCT_RE = re.compile(r"[^\w\s]")
_SPACE_RE = re.compile(r"\s+")
_MICKEY_RE = re.compile(r"\bmickey(?!\s+mouse)\b", re.IGNORECASE)

_compiled_entries: List[Dict[str, Any]] = []
_exact_lookup: Dict[str, Dict[str, Any]] = {}
_loaded_mtime: float = 0.0

_QA_CACHE_MAX = 500
_QA_CACHE_TTL_S = 1800.0
_qa_cache: OrderedDict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = OrderedDict()

_TTS_CACHE_MAX = 80
_tts_cache: OrderedDict[Tuple[str, str], bytes] = OrderedDict()


def normalize_query_text(text: str) -> str:
    """Normalize text for fast exact and fuzzy matching."""
    if not text:
        return ""
    cleaned = _MICKEY_RE.sub("miki", text.strip().lower())
    cleaned = _PUNCT_RE.sub(" ", cleaned)
    return _SPACE_RE.sub(" ", cleaned).strip()


def _meaningful_tokens(norm_text: str) -> frozenset[str]:
    if not norm_text:
        return frozenset()
    return frozenset(t for t in norm_text.split() if t not in _STOPWORDS and len(t) > 1)


def is_time_sensitive_query(text: str) -> bool:
    """Return True if query asks for live/current-affairs information that shouldn't use static cache."""
    low = (text or "").lower()
    if any(kw in low for kw in _REALTIME_KEYWORDS):
        if "miki" in low or "mickey" in low:
            return False
        return True
    return False


def _class_matches(entry_class: str, student_class: Optional[str]) -> bool:
    ec = (entry_class or "all").strip().lower()
    if ec == "all" or not student_class:
        return True
    try:
        sc = int(str(student_class).strip())
    except Exception:
        return True
    if "-" in ec:
        parts = ec.split("-", 1)
        try:
            return int(parts[0]) <= sc <= int(parts[1])
        except Exception:
            return True
    try:
        return int(ec) == sc
    except Exception:
        return True


def _load_probable_questions() -> None:
    global _compiled_entries, _exact_lookup, _loaded_mtime
    if not _PROBABLE_FILE.exists():
        _compiled_entries = []
        _exact_lookup = {}
        return

    try:
        mtime = _PROBABLE_FILE.stat().st_mtime
        if mtime == _loaded_mtime and _compiled_entries:
            return
        raw = json.loads(_PROBABLE_FILE.read_text(encoding="utf-8"))
        entries = raw.get("entries", []) if isinstance(raw, dict) else []
    except Exception as exc:
        logger.warning("Failed to load probable_questions.json: %s", exc)
        return

    compiled: List[Dict[str, Any]] = []
    exact_map: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("answer"):
            continue
        norm_questions: List[Tuple[str, frozenset[str]]] = []
        for q in entry.get("questions") or []:
            nq = normalize_query_text(str(q))
            if nq:
                norm_questions.append((nq, _meaningful_tokens(nq)))
                exact_map.setdefault(nq, entry)
        norm_keywords = [
            normalize_query_text(str(kw))
            for kw in (entry.get("keywords") or [])
            if normalize_query_text(str(kw))
        ]
        compiled.append(
            {
                "entry": entry,
                "norm_questions": norm_questions,
                "norm_keywords": norm_keywords,
            }
        )

    _compiled_entries = compiled
    _exact_lookup = exact_map
    _loaded_mtime = mtime


def match_probable_question(
    query: str,
    student_class: Optional[str] = None,
    subject: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Match a student query against local probable_questions.json with strict precision.
    Returns metadata + answer dict on confident match, or None so unrelated queries
    proceed to RAG / OpenAI.
    """
    _load_probable_questions()
    norm_q = normalize_query_text(query)
    if not norm_q or is_time_sensitive_query(norm_q):
        return None

    exact_entry = _exact_lookup.get(norm_q)
    if exact_entry and _class_matches(exact_entry.get("class", "all"), student_class):
        return {
            "id": exact_entry.get("id"),
            "answer": exact_entry["answer"],
            "category": exact_entry.get("category", "probable"),
            "subject": exact_entry.get("subject", "General"),
            "topic": exact_entry.get("topic", ""),
            "score": 1.0,
            "source": "PROBABLE_QA",
        }

    q_tokens = _meaningful_tokens(norm_q)
    q_word_count = len(norm_q.split())
    best_score = 0.0
    best_entry: Optional[Dict[str, Any]] = None

    for item in _compiled_entries:
        entry = item["entry"]
        if not _class_matches(entry.get("class", "all"), student_class):
            continue

        category = entry.get("category", "")
        if q_word_count <= 3 and category not in ("greeting", "identity"):
            has_exact_kw = any(
                len(kw.split()) >= 2 and kw in norm_q for kw in item["norm_keywords"]
            )
            if not has_exact_kw:
                continue

        entry_best = 0.0
        for var_norm, var_tokens in item["norm_questions"]:
            seq_sim = SequenceMatcher(None, norm_q, var_norm).ratio()
            token_overlap = 0.0
            if q_tokens and var_tokens:
                inter = len(q_tokens & var_tokens)
                union = len(q_tokens | var_tokens)
                token_overlap = inter / union if union else 0.0

            kw_hit = any(kw in norm_q for kw in item["norm_keywords"])
            combined = seq_sim
            if kw_hit and token_overlap >= 0.55:
                combined = max(combined, 0.55 * seq_sim + 0.45 * token_overlap + 0.12)
            elif token_overlap >= 0.75:
                combined = max(combined, 0.5 * seq_sim + 0.5 * token_overlap)

            if subject and entry.get("subject", "").lower() == subject.lower():
                combined += 0.02

            if combined > entry_best:
                entry_best = combined

        threshold = 0.90 if category == "greeting" else 0.84
        if entry_best >= threshold and entry_best > best_score:
            best_score = entry_best
            best_entry = entry

    if not best_entry:
        return None

    return {
        "id": best_entry.get("id"),
        "answer": best_entry["answer"],
        "category": best_entry.get("category", "probable"),
        "subject": best_entry.get("subject", "General"),
        "topic": best_entry.get("topic", ""),
        "score": round(min(best_score, 1.0), 3),
        "source": "PROBABLE_QA",
    }


def _cache_bucket(student_class: Optional[str]) -> str:
    try:
        c = int(str(student_class or "8").strip())
        if c <= 5:
            return "primary"
        if c <= 10:
            return "high"
        return "senior"
    except Exception:
        return "general"


def get_cached_qa_answer(query: str, student_class: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if is_time_sensitive_query(query):
        return None
    norm_q = normalize_query_text(query)
    if not norm_q:
        return None
    key = (_cache_bucket(student_class), norm_q)
    cached = _qa_cache.get(key)
    if not cached:
        return None
    ts, payload = cached
    if (time.monotonic() - ts) > _QA_CACHE_TTL_S:
        _qa_cache.pop(key, None)
        return None
    _qa_cache.move_to_end(key)
    return payload


def set_cached_qa_answer(query: str, student_class: Optional[str], answer: str, source: str) -> None:
    if not answer or is_time_sensitive_query(query):
        return
    norm_q = normalize_query_text(query)
    if not norm_q or len(norm_q) > 250:
        return
    key = (_cache_bucket(student_class), norm_q)
    _qa_cache[key] = (
        time.monotonic(),
        {"answer": answer, "source": source},
    )
    _qa_cache.move_to_end(key)
    while len(_qa_cache) > _QA_CACHE_MAX:
        _qa_cache.popitem(last=False)


async def lookup_qa_feed(
    query: str,
    student_class: Optional[str] = None,
    subject: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Check probable_questions.json first, then the in-memory QA answer cache."""
    probable = match_probable_question(query, student_class=student_class, subject=subject)
    if probable:
        return probable

    cached = get_cached_qa_answer(query, student_class=student_class)
    if cached:
        return {
            "answer": cached["answer"],
            "source": f"{cached.get('source', 'QA_CACHE')} (CACHED)",
            "category": "cached",
        }
    return None


def get_cached_tts_audio(text: str, voice: str = "coral") -> Optional[bytes]:
    key = (voice, (text or "").strip())
    audio = _tts_cache.get(key)
    if audio is not None:
        _tts_cache.move_to_end(key)
    return audio


def set_cached_tts_audio(text: str, audio_bytes: bytes, voice: str = "coral") -> None:
    clean = (text or "").strip()
    if not clean or not audio_bytes or len(clean) > 600:
        return
    key = (voice, clean)
    _tts_cache[key] = audio_bytes
    _tts_cache.move_to_end(key)
    while len(_tts_cache) > _TTS_CACHE_MAX:
        _tts_cache.popitem(last=False)

