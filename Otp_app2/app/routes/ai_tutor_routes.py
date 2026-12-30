from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from app.core.database import db
from app.utils.user_auth import get_current_user, admin_or_user
from app.utils.admin_auth import require_permission
from app.models.ai_tutor_models import TutorChatRequest, ChatMessage, TutorChatHistory
from datetime import datetime, timezone
from collections import defaultdict, deque
import asyncio
import logging
import os
import re
import time
from openai import (
    AsyncOpenAI,
    APIError,
    APITimeoutError,
    APIConnectionError,
    AuthenticationError,
    PermissionDeniedError,
    RateLimitError,
    InternalServerError,
)
from bson import ObjectId
from app.utils.ai_usage_logger import log_ai_usage
from app.utils.usage_guard import check_and_use_quota, reserve_quota, refund_quota
from app.services.web_search_service import execute_web_search, rank_source
from app.services.qa_feed_service import (
    is_time_sensitive_query,
    lookup_qa_feed,
    set_cached_qa_answer,
)
import numpy as np

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai-tutor", tags=["AI Tutor"])

# Initialize OpenAI Client (Async) with bounded timeout
client = AsyncOpenAI(
    api_key=os.getenv("OPENAI_API_KEY") or "sk-placeholder",
    timeout=25.0,
)

# Configurable RAG & operational constants
RAG_SIMILARITY_THRESHOLD = 0.25
RAG_TOP_K = 3
RAG_MAX_CHAPTERS = 500
RAG_CHUNK_SIZE = 1200
RAG_CHUNK_OVERLAP = 200
MAX_MESSAGE_LENGTH = 2000
MAX_REFILL_AMOUNT = 500
MAX_HISTORY_STORED = 50
RATE_LIMIT_MAX_REQUESTS = 20
RATE_LIMIT_WINDOW_SECONDS = 60.0

# In-memory per-student sliding-window rate limiter & recent duplicate cache
_rate_limit_buckets: dict[str, deque] = defaultdict(deque)
_in_flight_requests: set[tuple[str, str]] = set()
_recent_replies: dict[tuple[str, str], tuple[float, dict]] = {}


def _validate_student_object_id(student_id: str) -> ObjectId:
    if not student_id or not ObjectId.is_valid(str(student_id).strip()):
        raise HTTPException(status_code=400, detail="Invalid student_id format")
    return ObjectId(str(student_id).strip())


async def _verify_student_access(student_id: str, current_user: dict) -> ObjectId:
    """
    Enforce student ownership / parent linkage / admin role authorization.
    - Admin / Superadmin: allowed.
    - Student: token's `student_id` must match `student_id`.
    - Parent: token's `student_id` matches, or student's guardian/parent phone matches `sub`,
      or parent's `usertable.student_ids` contains `student_id`.
    """
    s_oid = _validate_student_object_id(student_id)
    role = (current_user or {}).get("role")
    if role in ("admin", "superadmin"):
        return s_oid

    usertype = (current_user or {}).get("usertype")
    token_student_id = (current_user or {}).get("student_id")
    if token_student_id and str(token_student_id) == str(s_oid):
        return s_oid

    if usertype == "parent":
        mobile = (current_user or {}).get("sub")
        student_doc = await db.students.find_one(
            {"_id": s_oid},
            {"guardian_phone": 1, "parent_mobile": 1, "father_phone": 1, "parent_phone": 1},
        )
        if student_doc and mobile:
            phones = {
                str(student_doc.get(k) or "").strip()
                for k in ("guardian_phone", "parent_mobile", "father_phone", "parent_phone")
            }
            if str(mobile).strip() in phones:
                return s_oid
        if mobile:
            parent_doc = await db.usertable.find_one(
                {"mobile_number": mobile, "usertype": "parent"},
                {"student_ids": 1},
            )
            if parent_doc:
                linked = {str(x) for x in (parent_doc.get("student_ids") or [])}
                if str(s_oid) in linked:
                    return s_oid

    raise HTTPException(status_code=403, detail="Unauthorized access to this student account")


def _check_rate_limit(student_id: str) -> None:
    now_ts = time.monotonic()
    q = _rate_limit_buckets[student_id]
    while q and (now_ts - q[0]) > RATE_LIMIT_WINDOW_SECONDS:
        q.popleft()
    if len(q) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please wait a moment before sending another question.",
        )
    q.append(now_ts)


def _is_non_retryable_openai_error(exc: Exception) -> bool:
    if isinstance(exc, (AuthenticationError, PermissionDeniedError)):
        return True
    if isinstance(exc, RateLimitError):
        err_str = str(exc).lower()
        if "insufficient_quota" in err_str or "credit_balance_exhausted" in err_str:
            return True
    return False


async def _call_openai_with_retry(
    call_fn,
    *,
    student_id: str,
    action_type: str,
    model: str,
    max_retries: int = 2,
):
    """
    Execute an OpenAI async call with bounded retries on transient errors,
    structured LLMOps latency/status logging, and zero retries on auth/quota errors.
    """
    last_exc = None
    for attempt in range(max_retries + 1):
        start_ts = time.monotonic()
        try:
            res = await call_fn()
            latency_ms = round((time.monotonic() - start_ts) * 1000, 1)
            usage = getattr(res, "usage", None)
            logger.info(
                "llmops_call status=success action=%s model=%s student=%s latency_ms=%s attempt=%s",
                action_type,
                model,
                student_id,
                latency_ms,
                attempt + 1,
            )
            if usage:
                try:
                    await log_ai_usage(student_id, action_type, model, usage)
                except Exception as log_err:
                    logger.warning("llmops_usage_log_failed action=%s err=%s", action_type, type(log_err).__name__)
            return res
        except Exception as exc:
            latency_ms = round((time.monotonic() - start_ts) * 1000, 1)
            last_exc = exc
            err_type = type(exc).__name__
            non_retryable = _is_non_retryable_openai_error(exc)
            is_transient = isinstance(exc, (APITimeoutError, APIConnectionError, InternalServerError, RateLimitError))
            logger.warning(
                "llmops_call status=error action=%s model=%s student=%s latency_ms=%s attempt=%s error_type=%s retryable=%s quota_exhausted=%s",
                action_type,
                model,
                student_id,
                latency_ms,
                attempt + 1,
                err_type,
                (not non_retryable and is_transient and attempt < max_retries),
                (isinstance(exc, RateLimitError) and non_retryable),
            )
            if non_retryable or not is_transient or attempt >= max_retries:
                raise
            backoff = 0.6 * (attempt + 1) if isinstance(exc, RateLimitError) else 0.2 * (attempt + 1)
            await asyncio.sleep(backoff)
    raise last_exc


async def search_web(query: str) -> str:
    """
    Perform a resilient multi-provider web search for current events or real-time facts.
    Uses generic, supported browser profiles with graceful multi-provider fallbacks.
    """
    return await execute_web_search(query)


def is_realtime_or_web_query(query: str) -> bool:
    """
    Identifies whether a student query requires current/real-time information (REALTIME_WEB)
    versus historical or conceptual questions (TEXTBOOK/HISTORICAL).
    """
    if not query:
        return False
    q = query.lower().strip()

    # Historical or conceptual/definitional check:
    # "Who was the first Chief Minister of Kerala?", "What is the role of a Chief Minister?"
    historical_definitional_patterns = [
        r'^\s*who was (the )?(first|former|1st|previous|past|earlier)\b',
        r'^\s*what is the role of\b',
        r'^\s*define\b',
        r'^\s*explain the role of\b',
        r'^\s*history of\b',
        r'^\s*what does a (chief minister|prime minister|president|governor) do\b',
    ]
    has_realtime_explicit_keyword = any(
        term in q for term in ["current", "currently", "latest", "now", "today", "2026", "recent", "recently", "present"]
    )
    if any(re.search(pat, q) for pat in historical_definitional_patterns) and not has_realtime_explicit_keyword:
        return False

    realtime_patterns = [
        r'\bwho is (the )?(current |present |active |incumbent )?(chief minister|cm|prime minister|pm|president|governor|cabinet minister|minister|speaker|deputy cm|leader of opposition|opposition leader|mla|mp|mayor)\b',
        r'\b(current|present|incumbent|active|latest|new) (chief minister|cm|prime minister|pm|president|governor|cabinet minister|minister|speaker|leader|government)\b',
        r'\b(chief minister|cm|prime minister|pm|president|governor|minister) of\b',
        r'\b(kerala cm|india pm|kerala chief minister|india prime minister)\b',
        r'\b(election results?|who won the election|cabinet ministers?|political transitions?|appointments?|resignations?|transfers?)\b',
        r'\b(government schemes?|current schemes?|latest policies?|recent news|current affairs|latest developments?|breaking news)\b',
        r'\b(who won|champion|champions|rankings?|tournament results?|world cup|olympics|ipl|cricket score)\b',
        r'\b(latest scientific|technological developments?|ai developments?|new discovery)\b',
        r'\b(current|currently|latest|today|recent|recently|now|2026|this year|this month)\b',
    ]
    return any(re.search(pat, q) for pat in realtime_patterns)


def deterministic_intent_fallback(query: str) -> str:
    """
    Safe deterministic fallback when LLM intent classification fails.
    Never classifies an academic question as CHAT to avoid accidental quota bypass.
    """
    if is_realtime_or_web_query(query):
        return "WEB"

    q = re.sub(r"[^a-z0-9\s]", " ", (query or "").lower()).strip()
    q = re.sub(r"\s+", " ", q)
    casual_exact = {
        "hi", "hello", "hey", "hii", "helo", "good morning", "good afternoon",
        "good evening", "good night", "thanks", "thank you", "thank you miki",
        "thanks miki", "how are you", "how are you miki", "hello miki", "hi miki",
        "hey miki", "ok", "okay", "nice", "great", "cool",
    }
    if q in casual_exact:
        return "CHAT"

    academic_hints = (
        "what", "why", "how", "explain", "define", "solve", "calculate",
        "formula", "theorem", "law", "equation", "history", "science",
        "math", "physics", "chemistry", "biology", "geography", "grammar",
        "photosynthesis", "newton", "chief minister", "prime minister",
    )
    if any(w in q.split() for w in academic_hints) or "?" in (query or "") or len(q.split()) > 4:
        return "TEXTBOOK"

    return "TEXTBOOK"


async def classify_intent(query: str, student_id: str = "ADMIN") -> str:
    """
    Decide if the user needs:
    - TEXTBOOK: Academic/Syllabus questions.
    - WEB: Current events, live data, political leaders, chief ministers.
    - CHAT: Casual conversation or greeting.
    """
    if is_realtime_or_web_query(query):
        return "WEB"

    prompt = f"""
    Classify the following student query into exactly one of these categories:
    1. TEXTBOOK (strictly academic syllabus concepts: e.g. photosynthesis, trigonometry, Newton's laws, cell division, grammar rules, historical events like 'Who was the first Chief Minister of Kerala?', conceptual questions like 'What is the role of a Chief Minister?').
    2. WEB (current events, live data, political leaders, current Chief Ministers, Prime Minister, President, governors, ministers, sports results, weather, news, facts that change over time).
    3. CHAT (greetings, personal questions, 'how are you', 'thank you', casual small talk).

    IMPORTANT:
    - "Who is the Chief Minister of Kerala?" -> WEB
    - "Who is the Prime Minister of India?" -> WEB
    - "Who was the first Chief Minister of Kerala?" -> TEXTBOOK
    - "What is the role of a Chief Minister?" -> TEXTBOOK

    Query: "{query}"

    Return ONLY the category name: TEXTBOOK, WEB, or CHAT.
    """
    try:
        response = await _call_openai_with_retry(
            lambda: client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
            ),
            student_id=student_id,
            action_type="AI Tutor - Intent",
            model="gpt-4o-mini",
            max_retries=1,
        )
        intent = (response.choices[0].message.content or "").strip().upper()
        if "TEXTBOOK" in intent:
            return "TEXTBOOK"
        if "WEB" in intent:
            return "WEB"
        if "CHAT" in intent:
            return "CHAT"
        return deterministic_intent_fallback(query)
    except Exception as e:
        logger.warning("Intent classification failed (%s); using deterministic fallback.", type(e).__name__)
        return deterministic_intent_fallback(query)


def _select_best_chunk(content: str, query: str) -> str:
    """Split long chapter content into overlapping semantic chunks and pick the best match."""
    if not content:
        return ""
    if len(content) <= RAG_CHUNK_SIZE:
        return content

    query_terms = {t for t in re.findall(r"[a-z0-9]{3,}", (query or "").lower())}
    best_chunk = content[:RAG_CHUNK_SIZE]
    best_overlap = -1
    step = max(200, RAG_CHUNK_SIZE - RAG_CHUNK_OVERLAP)
    for start in range(0, len(content), step):
        chunk = content[start:start + RAG_CHUNK_SIZE]
        if not chunk:
            break
        chunk_lower = chunk.lower()
        overlap = sum(1 for t in query_terms if t in chunk_lower)
        if overlap > best_overlap:
            best_overlap = overlap
            best_chunk = chunk
        if start + RAG_CHUNK_SIZE >= len(content):
            break
    return best_chunk


async def get_relevant_context(student_class: str, query: str, student_id: str = "ADMIN") -> str:
    """
    Retrieves relevant textbook content using Vector Search (Cosine Similarity)
    with dimension validation, bounded chapter loading, and semantic chunk selection.
    """
    logger.info("Searching Textbook Context for Class %s", student_class)

    # 1. Generate Embedding for Query
    try:
        response = await _call_openai_with_retry(
            lambda: client.embeddings.create(
                model="text-embedding-3-large",
                input=query,
            ),
            student_id=student_id,
            action_type="AI Tutor - Context",
            model="text-embedding-3-large",
            max_retries=1,
        )
        query_vector = np.asarray(response.data[0].embedding, dtype=np.float32)
        if query_vector.ndim != 1 or query_vector.size == 0 or not np.all(np.isfinite(query_vector)):
            logger.warning("Invalid query embedding shape or values")
            return ""
    except Exception as e:
        logger.error("Embedding generation error: %s", type(e).__name__)
        return ""

    # 2. Fetch bounded chapters for this class with field projection
    try:
        cursor = db.textbook_chapters.find(
            {"standard": str(student_class)},
            {"_id": 0, "subject": 1, "chapter_title": 1, "content": 1, "vector": 1, "passage_index": 1},
        )
        chapters = await cursor.to_list(length=RAG_MAX_CHAPTERS)
    except Exception as e:
        logger.error("Database error fetching textbook_chapters: %s", type(e).__name__)
        return ""

    if not chapters:
        logger.info("No textbook chapters found for class %s", student_class)
        return ""

    # 3. Compute Cosine Similarity with strict dimension & finiteness validation
    q_norm = float(np.linalg.norm(query_vector))
    if q_norm == 0.0:
        return ""

    q_dim = query_vector.shape[0]
    scored_chapters = []
    skipped_dim = 0
    for ch in chapters:
        raw_vec = ch.get("vector")
        if not raw_vec or not isinstance(raw_vec, (list, tuple, np.ndarray)):
            continue
        if len(raw_vec) != q_dim:
            skipped_dim += 1
            continue
        try:
            ch_vec = np.asarray(raw_vec, dtype=np.float32)
            if ch_vec.ndim != 1 or not np.all(np.isfinite(ch_vec)):
                continue
            ch_norm = float(np.linalg.norm(ch_vec))
            if ch_norm == 0.0:
                continue
            score = float(np.dot(query_vector, ch_vec) / (q_norm * ch_norm))
            scored_chapters.append((score, ch))
        except Exception:
            continue

    if skipped_dim > 0:
        logger.warning("Skipped %s chapters with mismatched embedding dimensions (expected %s)", skipped_dim, q_dim)

    scored_chapters.sort(key=lambda x: x[0], reverse=True)
    top_matches = scored_chapters[:RAG_TOP_K]

    context_text = ""
    for score, ch in top_matches:
        if score > RAG_SIMILARITY_THRESHOLD:
            snippet = _select_best_chunk(ch.get("content") or "", query)
            if snippet.strip():
                context_text += f"\n[TEXTBOOK: {ch.get('subject', 'General')} - {ch.get('chapter_title', '')}]\n{snippet}\n"

    return context_text


def is_exit_or_stop_command(message: str) -> bool:
    """Detect if the student wants to stop, leave, close, or exit the session."""
    if not message:
        return False
    msg = message.strip().lower()
    cleaned = re.sub(r'[^a-zA-Z0-9\s]', ' ', msg)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()

    stop_phrases = [
        "stop everything and leve miki",
        "stop everything and leave miki",
        "stop everything",
        "leave miki",
        "leve miki",
        "stop miki",
        "exit miki",
        "bye miki",
        "goodbye miki",
        "stop chat",
        "end chat",
        "stop session",
        "end session",
        "stop talking",
        "stop now",
        "see you later",
        "talk to you later",
    ]
    for sp in stop_phrases:
        if sp in cleaned:
            return True

    words = cleaned.split()
    if words and words[0] in ["stop", "exit", "quit", "leave", "leve", "bye", "goodbye"]:
        return True

    return False


# -----------------------------------------------------------------------------
# 💬 CHAT ENDPOINT
# -----------------------------------------------------------------------------
@router.post("/chat")
async def chat_with_tutor(
    payload: TutorChatRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(admin_or_user),
):
    """
    Hybrid Agent Miki:
    - Enforces student ownership / admin authorization
    - Atomically reserves and refunds quota on failure
    - Routes to [Textbook RAG] vs [Web Search] vs [Chat]
    - Adapts tone based on student class level.
    """
    student_id = (payload.student_id or "").strip()
    s_oid = await _verify_student_access(student_id, current_user)

    user_message = (payload.message or "").strip()
    if not user_message:
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(user_message) > MAX_MESSAGE_LENGTH:
        raise HTTPException(status_code=400, detail=f"Message exceeds maximum length of {MAX_MESSAGE_LENGTH} characters")

    _check_rate_limit(student_id)

    # Deduplicate rapid identical retries (prevents double quota deduction)
    dedup_key = (student_id, user_message.lower())
    now_mono = time.monotonic()
    cached = _recent_replies.get(dedup_key)
    if cached and (now_mono - cached[0]) < 3.0:
        return cached[1]
    if dedup_key in _in_flight_requests:
        raise HTTPException(status_code=409, detail="A duplicate request is already being processed.")

    # 1. Verify Student exists
    student = await db.students.find_one({"_id": s_oid})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    student_class = str(student.get("student_class", "general"))
    student_name = student.get("student_name", "Student")

    # 🛑 Handle Exit / Stop / Leave commands (Zero quota cost)
    if is_exit_or_stop_command(user_message):
        farewell_reply = (
            f"Goodbye, {student_name}! 👋 I've stopped our session as you requested. "
            "Whenever you are ready to study, ask questions, or learn something new, Miki will be right here for you. "
            "Have a wonderful day! 🌟"
        )
        new_messages = [
            {"role": "user", "content": user_message, "timestamp": datetime.now(timezone.utc)},
            {"role": "assistant", "content": farewell_reply, "timestamp": datetime.now(timezone.utc)},
        ]
        await db.ai_tutor_chats.update_one(
            {"student_id": student_id},
            {
                "$set": {"updated_at": datetime.now(timezone.utc)},
                "$push": {"messages": {"$each": new_messages, "$slice": -MAX_HISTORY_STORED}},
            },
            upsert=True,
        )
        return {
            "status": "success",
            "student_id": student_id,
            "reply": farewell_reply,
            "source": "SESSION_END",
        }

    # ⚡ Fast Local Probable Q&A + QA Cache Lookup (Zero OpenAI cost)
    qa_hit = await lookup_qa_feed(user_message, student_class=student_class)
    if qa_hit and qa_hit.get("answer"):
        result_payload = {
            "status": "success",
            "student_id": student_id,
            "reply": qa_hit["answer"],
            "source": qa_hit.get("source", "PROBABLE_QA"),
        }
        _recent_replies[dedup_key] = (time.monotonic(), result_payload)
        return result_payload

    # 2. Determine Teacher Persona (Adaptive Tone)
    try:
        class_num = int(student_class)
    except Exception:
        class_num = 8

    if class_num <= 5:
        tone_instruction = """
        You are a kind, energetic PRIMARY SCHOOL TEACHER. 
        - Use simple words and fun analogies. 
        - Be very encouraging (use emojis like 🌟, 📚).
        - Keep explanations short and playful.
        """
    elif class_num <= 10:
        tone_instruction = """
        You are a helpful HIGH SCHOOL TEACHER.
        - Be clear, structured, and informative.
        - Encourage critical thinking.
        - Use a professional but approachable tone.
        """
    else:
        tone_instruction = """
        You are a PROFESSOR / SENIOR TUTOR.
        - Provide detailed, academic answers.
        - Focus on concepts and depth.
        - Treat the student as a young adult learner.
        """

    current_time = datetime.now().strftime("%A, %d %B %Y, %I:%M %p")

    # 3. Router: Classify Intent (bypass web search for questions about MIKI's own identity)
    msg_lower = user_message.lower().strip()
    is_explicit_mouse = "mickey mouse" in msg_lower
    is_miki_identity_q = (not is_explicit_mouse) and any(
        phrase in msg_lower
        for phrase in (
            "what is miki", "who is miki", "who are you", "full form of miki",
            "miki full form", "about miki", "meaning of miki",
            "who is mickey", "what is mickey", "about mickey", "full form of mickey",
            "who built miki", "who build miki", "who created miki", "who developed miki",
            "who made miki", "who built mickey", "who created mickey",
            "logiprompt", "miki team", "miki developer",
            "who is the ceo", "chief of operations", "who owns miki", "which company",
        )
    )
    if is_miki_identity_q:
        intent = "GENERAL"
    else:
        intent = await classify_intent(user_message, student_id=student_id)

    rag_context = ""
    source_type = "GENERAL KNOWLEDGE"
    quota_reserved = False

    _in_flight_requests.add(dedup_key)
    try:
        # 🚨 Atomic Quota Reservation BEFORE expensive RAG/Web/GPT calls
        if intent in ["TEXTBOOK", "WEB"]:
            try:
                await reserve_quota(student_id, "tutor", cost=1)
                quota_reserved = True
            except HTTPException as he:
                if he.status_code == 402:
                    quota_reply = (
                        f"Hi {student_name}! You've reached your AI Tutor question limit on your current plan. "
                        "Please upgrade to Miki Plus or Pro to continue asking unlimited questions and unlock all features! 🌟"
                    )
                    return {
                        "status": "quota_exceeded",
                        "student_id": student_id,
                        "reply": quota_reply,
                        "source": "LIMIT_REACHED",
                        "quota_exceeded": True,
                    }
                raise

        async def _fetch_context() -> tuple[str, str]:
            if intent == "TEXTBOOK":
                ctx = await get_relevant_context(student_class, user_message, student_id=student_id)
                return ctx, ("TEXTBOOK" if ctx else "GENERAL KNOWLEDGE")
            if intent == "WEB":
                try:
                    ctx = await search_web(user_message)
                except Exception as web_err:
                    logger.warning("web_search_error student=%s err=%s", student_id, type(web_err).__name__)
                    ctx = ""
                return ctx, ("REALTIME_WEB" if ctx else "REALTIME_WEB (UNVERIFIED)")
            return "", "GENERAL KNOWLEDGE"

        (rag_context, source_type), history_obj = await asyncio.gather(
            _fetch_context(),
            db.ai_tutor_chats.find_one({"student_id": student_id}),
        )

        current_year = datetime.now().year

        # 4. Construct System Prompt
        system_prompt = f"""
        {tone_instruction}
        
        Your name is 'Miki', an intelligent, student-friendly AI Tutor.
        Current System Date & Time: {current_time} (Year: {current_year}).
        Student Name: {student_name}
        Student Class: {student_class}
        Source of Information: {source_type}.

        === ABOUT MIKI (IDENTITY) ===
        - MIKI stands for "Mentoring Intelligence for Key Insights".
        - MIKI is a Generative AI-powered educational platform and smart learning companion developed by Logiprompt Techno Solutions India Pvt. Ltd., based in Trivandrum, Kerala, India.
        - Logiprompt Techno Solutions India Pvt. Ltd. works in software development, Artificial Intelligence, Machine Learning, Generative AI, and educational technology.
        - Company Leadership: CEO is Rajeev Raju; Chief of Operations is Aneesh Ramachandran.
        - MIKI Development Team:
          * AI and Data Science Team: Shihab, Akhila, Akhil, and Varsha (works on artificial intelligence, machine learning, generative AI, intelligent tutoring, question generation, and other AI-powered features).
          * Application Development Team: Sourav (responsible for application development).
        - If the student asks "What is Miki?", "Who is Miki?", "Who is Mickey?", "Who built Miki?", "Who created Miki?", or asks about Logiprompt Techno Solutions or the MIKI team, answer clearly using these exact details.
        - When the user asks "Who is Mickey?" or writes "Mickey" (unless they explicitly ask about "Mickey Mouse"), understand they are asking about the MIKI application / AI assistant — NEVER confuse MIKI with Mickey Mouse.

        === MIKI AI TUTOR – CURRENT AFFAIRS AND REAL-TIME INFORMATION INSTRUCTIONS ===

        1. CURRENT DATE AWARENESS:
        - Today's date is {current_time}.
        - Never assume that pretrained model knowledge represents the latest facts.
        - Information regarding government positions, political leadership, elections, appointments, sports results, technology updates, and recent events is strictly time-sensitive.

        2. REAL-TIME FACTUAL ACCURACY:
        - For all current affairs and real-time questions, strictly prioritize and rely on verified WEB/NEWS CONTEXT rather than outdated pretrained knowledge.
        - Always identify the active incumbent from the verified search results provided in the context.

        3. SOURCE PRIORITY:
        - Prioritize official government websites (.gov.in, .nic.in), Election Commission of India (eci.gov.in), and reputable news organizations.

        4. CONFLICT RESOLUTION:
        - If pretrained model knowledge conflicts with verified recent information: ALWAYS prioritize the verified recent information.

        5. FALLBACK BEHAVIOUR:
        - If web search is unavailable or no reliable recent information is found:
          - Do not guess, speculate, or fabricate current officeholders or breaking news.
          - Clearly inform the student that the latest real-time information could not be verified online as of today.

        6. ANSWER GENERATION (STUDENT-FRIENDLY):
        - Give the direct answer first, mention the relevant date/year when available, keep answers concise, and communicate ONLY in English.
        """

        messages_context = [{"role": "system", "content": system_prompt}]

        # 5. Chat History (Context Window — fetched concurrently above)
        if history_obj:
            recent_msgs = [
                m for m in (history_obj.get("messages") or [])[-4:]
                if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")
            ]
            for m in recent_msgs:
                messages_context.append({"role": m["role"], "content": m["content"]})

        # 6. Add Context & User Query
        if rag_context:
            final_user_msg = f"""
            CONTEXT ({source_type}):
            {rag_context}
            
            Using the above verified context, answer the student's question accurately: "{user_message}"
            """
            messages_context.append({"role": "user", "content": final_user_msg})
        elif source_type.startswith("REALTIME_WEB"):
            final_user_msg = f"""
            [NOTICE: Real-time web search returned no verified recent sources for this current-affairs query.]
            
            Question: "{user_message}"
            
            INSTRUCTION: Follow Fallback Rule 5. Do not guess. Inform the student that real-time verification was unavailable online, and provide only verified historical facts with dates if known.
            """
            messages_context.append({"role": "user", "content": final_user_msg})
        else:
            messages_context.append({"role": "user", "content": user_message})

        # 7. Generate Response (refund reserved quota on failure)
        try:
            try:
                response = await _call_openai_with_retry(
                    lambda: client.chat.completions.create(
                        model="gpt-4o",
                        messages=messages_context,
                        temperature=0.6,
                        max_tokens=500,
                    ),
                    student_id=student_id,
                    action_type="AI Tutor",
                    model="gpt-4o",
                    max_retries=2,
                )
            except RateLimitError as primary_rl_err:
                if _is_non_retryable_openai_error(primary_rl_err):
                    raise
                logger.warning("ai_tutor_fallback_to_mini student=%s", student_id)
                response = await _call_openai_with_retry(
                    lambda: client.chat.completions.create(
                        model="gpt-4o-mini",
                        messages=messages_context,
                        temperature=0.6,
                        max_tokens=500,
                    ),
                    student_id=student_id,
                    action_type="AI Tutor",
                    model="gpt-4o-mini",
                    max_retries=1,
                )
            ai_reply = (response.choices[0].message.content or "").strip()
            if not ai_reply:
                raise ValueError("Empty response from AI model")
        except Exception as ai_err:
            if quota_reserved:
                await refund_quota(student_id, "tutor", cost=1)
                quota_reserved = False
            logger.error("ai_tutor_generation_failed student=%s err=%s", student_id, type(ai_err).__name__)
            if isinstance(ai_err, RateLimitError):
                if _is_non_retryable_openai_error(ai_err):
                    raise HTTPException(
                        status_code=503,
                        detail="AI Tutor is temporarily unavailable because OpenAI API credits are exhausted. Please top up billing or update OPENAI_API_KEY.",
                    )
                raise HTTPException(status_code=503, detail="AI Tutor is temporarily unavailable due to rate limits. Please try again in a moment.")
            if isinstance(ai_err, (AuthenticationError, PermissionDeniedError)):
                raise HTTPException(status_code=503, detail="AI Tutor service configuration error.")
            raise HTTPException(status_code=502, detail="AI Tutor is temporarily unable to respond. Your question quota was not deducted.")

        # 8. Cache non-time-sensitive answers & save Conversation (bounded & deduplicated)
        if source_type in ("TEXTBOOK", "GENERAL KNOWLEDGE") and not is_time_sensitive_query(user_message):
            set_cached_qa_answer(user_message, student_class, ai_reply, source_type)

        new_messages = [
            {"role": "user", "content": user_message, "timestamp": datetime.now(timezone.utc)},
            {"role": "assistant", "content": ai_reply, "timestamp": datetime.now(timezone.utc)},
        ]
        await db.ai_tutor_chats.update_one(
            {"student_id": student_id},
            {
                "$set": {"updated_at": datetime.now(timezone.utc)},
                "$push": {"messages": {"$each": new_messages, "$slice": -MAX_HISTORY_STORED}},
            },
            upsert=True,
        )

        result_payload = {
            "status": "success",
            "student_id": student_id,
            "reply": ai_reply,
            "source": source_type,
        }
        _recent_replies[dedup_key] = (time.monotonic(), result_payload)
        return result_payload
    except HTTPException:
        if quota_reserved:
            await refund_quota(student_id, "tutor", cost=1)
        raise
    except Exception:
        if quota_reserved:
            await refund_quota(student_id, "tutor", cost=1)
        raise
    finally:
        _in_flight_requests.discard(dedup_key)


@router.get("/history/{student_id}")
async def get_chat_history(student_id: str, current_user: dict = Depends(admin_or_user)):
    """Fetch past conversational history (ownership/admin verified)."""
    await _verify_student_access(student_id, current_user)
    history = await db.ai_tutor_chats.find_one({"student_id": student_id})

    if not history:
        return {"messages": []}

    return {"messages": history.get("messages", [])}


@router.get("/quota/{student_id}")
async def get_tutor_quota(student_id: str, current_user: dict = Depends(admin_or_user)):
    """Fetch the student's remaining tutor questions and daily limit (ownership/admin verified)."""
    s_oid = await _verify_student_access(student_id, current_user)

    student = await db.students.find_one({"_id": s_oid})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    tier = student.get("subscription", {}).get("current_tier", "basic")
    buckets = student.get("usage_buckets", {})
    balance = buckets.get("tutor_balance_qs", 0)

    basic_plan = await db.subscription_plans.find_one({"_id": tier})
    daily_limit = basic_plan.get("buckets", {}).get("tutor_balance_qs", 15) if basic_plan else 15

    return {
        "status": "success",
        "student_id": student_id,
        "current_tier": tier,
        "tutor_balance_qs": balance,
        "daily_limit": daily_limit,
    }


@router.post("/refill-quota/{student_id}")
async def refill_tutor_quota(
    student_id: str,
    amount: int = 25,
    current_admin: dict = Depends(require_permission("User Management", "update")),
):
    """Admin-only endpoint to refill tutor questions for a student."""
    s_oid = _validate_student_object_id(student_id)
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Refill amount must be a positive integer")
    if amount > MAX_REFILL_AMOUNT:
        raise HTTPException(status_code=400, detail=f"Refill amount cannot exceed {MAX_REFILL_AMOUNT}")

    student = await db.students.find_one({"_id": s_oid})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    await db.students.update_one(
        {"_id": s_oid},
        {
            "$inc": {"usage_buckets.tutor_balance_qs": amount},
            "$set": {
                "subscription.quota_upgraded_v2": True,
                "subscription.last_tutor_reset_date": datetime.now(timezone.utc),
            },
        },
    )

    updated_student = await db.students.find_one({"_id": s_oid})
    new_bal = updated_student.get("usage_buckets", {}).get("tutor_balance_qs", 0)

    return {
        "status": "success",
        "message": f"Successfully refilled {amount} tutor questions.",
        "new_tutor_balance": new_bal,
    }
