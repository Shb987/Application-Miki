
from fastapi import APIRouter, UploadFile, File, Form, Body, HTTPException, Request, BackgroundTasks, Query
from datetime import datetime, timezone
from typing import List, Optional
from bson import ObjectId
import pdfplumber
import uuid
import json
import os
import re
import asyncio
from app.report.scert_pdf_professional import save_scert_question_paper
from app.report.primary_pdf_layout import save_primary_question_paper
from app.utils.admin_auth import require_permission
from fastapi import Depends
from app.core.database import db
from app.utils.timezone_utils import get_ist_now, to_ist_iso
from openai import AsyncOpenAI
import base64
import io
from PIL import Image
import pymupdf  # Standard PyMuPDF import

# --------------------------
# CONFIGURATION / CONSTANTS
# --------------------------

# OpenAI Client (Async — non-blocking event loop)
client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY") or "sk-placeholder")
print("OpenAI AsyncClient Initialized Successfully!")

router = APIRouter(tags=["Exam Module"])

UPLOAD_DIR = "app/static/textbook"
os.makedirs(UPLOAD_DIR, exist_ok=True)

GENERATED_PDF_DIR = "app/static/generated_papers"
os.makedirs(GENERATED_PDF_DIR, exist_ok=True)


async def log_admin_activity(username: str, role: str, action: str, details: str, status: str = "success"):
    await db.admin_activity_logs.insert_one({
        "username": username,
        "role": role,
        "action": action,
        "status": status,
        "details": details,
        "timestamp": datetime.now(timezone.utc),
    })


def determine_language_from_subject(subject: str, text_sample: str = None) -> str:
    """
    Language Routing Approach:
    - If subject is 'Hindi' or contains 'hindi' -> 'hi' (Hindi prompt)
    - If subject is 'Malayalam' or contains 'malayalam' -> 'ml' (Malayalam prompt)
    - All other subjects (English, Science, Maths, Social Science, etc.) -> 'en' (English prompt)
    """
    subj_clean = (subject or "").strip().lower()
    if "hindi" in subj_clean or subj_clean == "hi":
        return "hi"
    elif "malayalam" in subj_clean or subj_clean == "ml":
        return "ml"
    return "en"



# --------------------------
# EXAM BLUEPRINTS
# --------------------------

PRIMARY_PEDAGOGY_PROMPT = """
You are an experienced and friendly Primary School Teacher for Standards 1-5.
Your task is to generate a fun, engaging, age-appropriate, and academically rigorous question paper.

### CRITICAL ACCURACY, PEDAGOGY & QUESTION PAPER DIRECTIVES ###

1. NO DUPLICATE QUESTIONS OR REPEATED SCENARIOS:
   - Do NOT repeat the same question, scenario, numerical values, or substantially similar question across different sections.
   - Section D/C MUST NOT repeat or rephrase questions from earlier sections.
   - Real-life scenarios (e.g. horse grazing, car wipers, umbrella ribs, lighthouse, round table cover, circle segment designs) MUST NOT be used more than once in the entire paper.

2. AVOID SAME-SKILL REPETITION:
   - Do NOT ask multiple questions that test exactly the same formula, algorithm, or recall skill unnecessarily. Each question must test a distinct concept or skill.

3. STRICT DIFFICULTY PROGRESSION:
   - Questions must become progressively more complex from Section A → Section B → Section C → Section D.
   - Higher-mark questions (3-5 marks) MUST require multiple logical steps, application, or reasoning, and MUST NOT simply be longer versions of 1-mark or 2-mark questions.

4. SUFFICIENT & UNAMBIGUOUS INFORMATION:
   - Every question must contain all required information to solve it uniquely.
   - Never create ambiguous questions (e.g., asking for the area of a "design" without stating its shape and dimensions).
   - Wording must be unambiguous: explicitly state whether major/minor sector or major/minor segment is meant.

5. FIX DIAGRAM REFERENCES:
   - NEVER refer to "as shown in the figure", "look at the diagram below", or missing visual images. If a diagram is not explicitly provided, write the question as a self-contained text question with all measurements stated.

6. REMOVE UNNECESSARY INFORMATION:
   - Do not include irrelevant information that is unnecessary for solving the problem.

7. BALANCE QUESTION TYPES:
   - Include a balanced mix of conceptual, computational, application-based, reasoning, and higher-order questions suitable for Standards 1-5.

8. NO MCQ QUESTIONS:
   - Do NOT generate Multiple Choice Questions (MCQ). Generate direct text-based questions (Very Short, Short, Fill in the Blanks, True/False, Essay).

9. NO REDUNDANT PHRASING:
   - Ask questions directly. Do NOT prepend with "Fill in the blank:", "True or False:", "Choose the correct answer:", etc.
"""


MIDDLE_SCHOOL_PEDAGOGY_PROMPT = """
You are an experienced Middle School Teacher for Standards 6-8.
Your task is to generate a clear, engaging, academically appropriate, and structurally perfect question paper.

### CRITICAL ACCURACY, PEDAGOGY & QUESTION PAPER DIRECTIVES ###

1. NO DUPLICATE QUESTIONS OR REPEATED SCENARIOS:
   - Do NOT repeat the same question, scenario, numerical values, or substantially similar question across different sections.
   - Section D MUST NOT repeat or rephrase questions from Section C or earlier sections.
   - Real-life scenarios (e.g. horse grazing in a field, car wipers, umbrella, lighthouse warning, round table cover, circle segment calculations) MUST NOT be repeated across sections or papers. Each real-world scenario must appear at most once.

2. AVOID SAME-SKILL REPETITION:
   - Do NOT ask multiple questions that test exactly the same formula or recall skill. Each question must assess a distinct learning outcome.

3. STRICT DIFFICULTY PROGRESSION:
   - Questions must become progressively more complex from Section A → Section B → Section C → Section D.
   - A 4-mark or 5-mark question MUST require multiple logical steps, reasoning, or application, and MUST NOT be a longer/repeated version of a 2-mark or 3-mark question.

4. SUFFICIENT & UNAMBIGUOUS INFORMATION:
   - Every question must contain all information required to solve it uniquely.
   - Clearly state shapes, lengths, angles, and regions. Always explicitly specify major vs. minor sector/segment where applicable.

5. FIX DIAGRAM REFERENCES:
   - NEVER generate questions referencing missing figures ("as shown in the diagram", "refer to the graph below"). If visual content is unavailable, write self-contained text questions with all geometric parameters explicitly given.

6. REMOVE UNNECESSARY INFORMATION:
   - Avoid adding extraneous, irrelevant details that detract from the core problem.

7. BALANCE QUESTION TYPES:
   - Provide a balanced mix of conceptual, computational, application-based, analytical, and higher-order questions.

8. NO MCQ QUESTIONS:
   - Do NOT generate Multiple Choice Questions (MCQ). Generate direct text-based questions.

9. NO REDUNDANT PHRASING:
   - Ask questions directly without unnecessary instructional prefixes.
"""


SECONDARY_PEDAGOGY_PROMPT = """
You are an experienced Secondary School Teacher for Standards 9-10.
Your task is to generate an academically rigorous, examination-appropriate, and flawlessly structured question paper.

### CRITICAL ACCURACY, PEDAGOGY & QUESTION PAPER DIRECTIVES ###

1. NO DUPLICATE QUESTIONS OR REPEATED SCENARIOS:
   - Do NOT repeat the same question, scenario, numerical values, or substantially similar question in different sections.
   - In particular, Section D MUST NOT repeat questions from Section C (such as horse grazing, car wipers, umbrella, lighthouse, table cover, circle segment questions). Section D MUST present distinct, higher-level topics and multi-step applications.
   - Specific real-life scenarios MUST NOT be repeated anywhere in the paper.

2. AVOID SAME-SKILL REPETITION:
   - Do NOT ask multiple questions that test exactly the same formula or skill (e.g., repeating basic area-of-circle or direct formula-recall questions unnecessarily).

3. STRICT DIFFICULTY PROGRESSION & MARKS DEPTH:
   - Section A (1 mark): Knowledge, recall, recognition, direct calculation, short questions.
   - Section B (2 marks): Understanding, short explanation, 1-2 step applications.
   - Section C (3 marks): Multi-step application, problem solving, interpretation.
   - Section D (4-5 marks): Higher-Order Thinking Skills (HOTS), multi-step reasoning, geometric proofs, or complex real-world synthesis. A 5-mark question MUST require multiple distinct steps and deep reasoning, not simply longer wording.

4. SUFFICIENT & UNAMBIGUOUS INFORMATION:
   - Every question must contain all required information to solve it uniquely. Avoid ambiguous phrasing like asking for the area of a "design" without stating its exact shape and measurements.
   - Wording must be unambiguous: explicitly state whether major/minor sector or major/minor segment is meant.

5. FIX DIAGRAM REFERENCES:
   - NEVER refer to a figure, diagram, graph, table, or image ("shown in figure", "as shown below") unless the visual is actually supplied. If unavailable, provide all geometric measurements and conditions explicitly in text.

6. REMOVE UNNECESSARY INFORMATION:
   - Keep questions focused and concise without unnecessary clutter unless intended as a specific analytical distractor.

7. BALANCE QUESTION TYPES:
   - Maintain a balanced distribution of conceptual, computational, application-based, reasoning, proof-based, and higher-order analytical questions.

8. NO MCQ QUESTIONS:
   - Do NOT generate Multiple Choice Questions (MCQ). Generate direct text-based questions.

9. INTERNAL CHOICE / OR FORMATTING:
   - Format internal choices clearly with "OR" and ensure alternative questions have equivalent marks and difficulty.

10. DO NOT REVEAL SIMILARITY / CONGRUENCE CRITERIA IN QUESTION STEMS:
    - Do NOT explicitly reveal the similarity or congruence criterion (AAA, SSS, SAS, ASA, AAS, RHS) in proof or application questions unless explicitly asking the student to identify it. Describe given conditions and ask the student to determine the criterion or prove similarity.
"""


HIGHER_SECONDARY_PEDAGOGY_PROMPT = """
You are an experienced Higher Secondary School Teacher for Standards 11-12.
Your task is to generate a rigorous, examination-oriented, and impeccably structured question paper.

### CRITICAL ACCURACY, PEDAGOGY & QUESTION PAPER DIRECTIVES ###

1. NO DUPLICATE QUESTIONS OR REPEATED SCENARIOS:
   - Do NOT repeat the same question, scenario, numerical values, or substantially similar question across different sections.
   - Section D and Section E MUST NOT repeat or rephrase questions from earlier sections.
   - Real-world application scenarios MUST NOT be repeated across sections or papers.

2. AVOID SAME-SKILL REPETITION:
   - Each question must assess a distinct mathematical, scientific, or analytical skill. Avoid repeating direct formula recall or identical computation types.

3. STRICT DIFFICULTY PROGRESSION & MARKS DEPTH:
   - Clear cognitive progression from Section A (recall/direct) through Section E (HOTS/advanced multi-step analysis/evaluation).
   - Higher-mark questions (4-5 marks) MUST require multi-step reasoning, derivation, or complex application, not merely longer text.

4. SUFFICIENT & UNAMBIGUOUS INFORMATION:
   - Questions must be self-contained and mathematically/conceptually rigorous with all necessary variables, boundary conditions, and parameters defined.

5. FIX DIAGRAM REFERENCES:
   - NEVER refer to missing visuals ("as shown in figure"). Write complete text-based descriptions with exact parameters if visual diagrams are not supplied.

6. REMOVE UNNECESSARY INFORMATION:
   - Ensure clean, precise statement of problem conditions without irrelevant noise.

7. BALANCE QUESTION TYPES & CORRECT FORMATTING:
   - Include conceptual, analytical, computational, derivation, and application questions.
   - Do NOT generate Multiple Choice Questions (MCQ). Internal choices must be clearly formatted as OR.

8. DO NOT REVEAL SIMILARITY / CONGRUENCE CRITERIA IN QUESTION STEMS:
   - Do NOT explicitly state the similarity or congruence criterion (AAA, SSS, SAS, ASA, etc.) in the question text. Require the student to determine the criterion or prove similarity from the given geometric conditions.
"""

# --------------------------
# UTILITIES
# --------------------------

def _safe(obj, key, default=""):
    return obj.get(key, default) if isinstance(obj, dict) else default

def get_exam_structure(standard: int, total: int):
    """
    Blueprint mapping according to official grade standards and total marks (40, 50, 80, 100):
    - Primary (1-5): 40, 50, 80, 100 Marks (plus legacy 30)
    - Middle (6-8): 40, 50, 80, 100 Marks
    - High School (9-10): 40, 50, 80, 100 Marks
    - Plus Two (11-12): 40, 50, 80, 100 Marks (plus legacy 60)
    """
    # Primary Standards (1-5)
    if standard <= 5:
        allowed_types = ["FillInTheBlanks", "MatchTheFollowing", "TrueFalse", "PictureBased", "VeryShort", "Short"]
        if total == 40:
            sections = {"A": (1, 10), "B": (2, 5), "C": (3, 4), "D": (4, 2)}
            return (allowed_types, sections)
        elif total == 80:
            sections = {"A": (1, 16), "B": (2, 10), "C": (3, 8), "D": (4, 5)}
            return (allowed_types, sections)
        elif total == 100:
            sections = {"A": (1, 20), "B": (2, 15), "C": (3, 10), "D": (4, 5)}
            return (allowed_types, sections)
        elif total == 30:
            sections = {"A": (1, 10), "B": (2, 5), "C": (5, 2)}
            return (["FillInTheBlanks", "MatchTheFollowing", "TrueFalse", "PictureBased", "VeryShort"], sections)
        else:  # Default 50 marks
            sections = {"A": (1, 10), "B": (2, 5), "C": (3, 5), "D": (5, 3)}
            return (allowed_types, sections)

    # Middle Standards (6-8)
    if standard <= 8:
        if total == 40:
            allowed_types = ["FillInTheBlanks", "TrueFalse", "VeryShort", "Short", "Reasoning"]
            sections = {"A": (1, 8), "B": (2, 6), "C": (3, 4), "D": (4, 2)}
            return (allowed_types, sections)
        elif total == 80:
            allowed_types = ["FillInTheBlanks", "TrueFalse", "VeryShort", "Short", "ShortEssay", "Reasoning"]
            sections = {"A": (1, 6), "B": (2, 6), "C": (3, 10), "D": (4, 8)}
            return (allowed_types, sections)
        elif total == 100:
            allowed_types = ["FillInTheBlanks", "TrueFalse", "VeryShort", "Short", "ShortEssay", "Reasoning"]
            sections = {"A": (1, 10), "B": (2, 10), "C": (3, 10), "D": (4, 5), "E": (5, 4)}
            return (allowed_types, sections)
        else:  # Default 50 marks
            allowed_types = ["FillInTheBlanks", "TrueFalse", "VeryShort", "Short", "Reasoning"]
            sections = {"A": (1, 10), "B": (2, 5), "C": (3, 5), "D": (5, 3)}
            return (allowed_types, sections)

    # High School Standards (9-10)
    if standard in [9, 10]:
        allowed_types = ["VeryShort", "Short", "Essay", "Apply", "Analyze", "CaseStudy"]
        if total == 40:
            sections = {"A": (1, 8), "B": (2, 6), "C": (3, 4), "D": (4, 2)}
            return (allowed_types, sections)
        elif total == 50:
            sections = {"A": (1, 10), "B": (2, 5), "C": (3, 5), "D": (5, 3)}
            return (allowed_types, sections)
        elif total == 100:
            sections = {"A": (1, 10), "B": (2, 10), "C": (3, 10), "D": (4, 5), "E": (5, 4)}
            return (allowed_types, sections)
        else:  # Default 80 marks
            sections = {"A": (1, 8), "B": (2, 6), "C": (3, 10), "D": (5, 6)}
            return (allowed_types, sections)

    # Plus Two Standards (11-12)
    allowed_types = ["VeryShort", "Short", "Essay", "Apply", "Analyze", "CaseStudy", "Diagram"]
    if total == 40:
        sections = {"A": (1, 8), "B": (2, 6), "C": (3, 4), "D": (4, 2)}
        return (allowed_types, sections)
    elif total == 50:
        sections = {"A": (1, 10), "B": (2, 5), "C": (3, 5), "D": (5, 3)}
        return (allowed_types, sections)
    elif total == 100:
        sections = {"A": (1, 10), "B": (2, 10), "C": (3, 10), "D": (4, 5), "E": (5, 4)}
        return (allowed_types, sections)
    elif total == 60:
        sections = {"A": (1, 10), "B": (2, 5), "C": (3, 5), "D": (5, 5)}
        return (allowed_types, sections)
    else:  # Default 80 marks
        sections = {"A": (1, 10), "B": (2, 5), "C": (3, 5), "D": (4, 5), "E": (5, 5)}
        return (allowed_types, sections)

def normalize_text(text: str) -> str:
    """Collapses characters separated by spaces and artifacts like 'WWeeaatthheerr'."""
    if not text: return ""
    import re
    import unicodedata
    
    # 0. Clean Latin diacritics (e.g., Nāṭyaśāstra -> Natyasastra) to prevent rendering black boxes (■)
    normalized = unicodedata.normalize('NFD', text)
    text = "".join(c for c in normalized if not (0x0300 <= ord(c) <= 0x036F))
    text = unicodedata.normalize('NFC', text)

    # 1. Collapse characters separated by spaces (G e n e t i c s -> Genetics)
    text = re.sub(r'(?<=\b[A-Za-z]) (?=[A-Za-z]\b)', '', text)
    # 2. Handle "1 1" -> "1" (common PDF artifact for numbers)
    text = re.sub(r'(\b\d)\s+(\d\b)', r'\1\2', text)
    # 3. Handle doubled letters (WWeeaatthheerr -> Weather)
    def de_double(m):
        s = m.group(0)
        if len(s) >= 4 and all(s[i] == s[i+1] for i in range(0, len(s), 2)):
            fixed = "".join([s[i] for i in range(0, len(s), 2)])
            return fixed
        return s
    text = re.sub(r'([A-Za-z])\1([A-Za-z])\2', de_double, text)
    return text

async def extract_text_via_vision(file_path: str, status_query: dict = None) -> str:
    """Converts PDF pages to images and uses GPT-4o-mini Vision to extract text."""
    print(f"[VISION-EXTRACT] Starting Vision-based extraction for: {file_path}")
    combined_text = ""
    try:
        doc = pymupdf.open(file_path)
        for i in range(len(doc)):
            print(f"[VISION-EXTRACT] Processing Page {i+1}/{len(doc)}...")
            page = doc.load_page(i)
            # Higher DPI for better OCR quality
            pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2))
            img_data = pix.tobytes("png")
            base64_image = base64.b64encode(img_data).decode('utf-8')

            print(f"[VISION-EXTRACT] Sending Page {i+1} to OpenAI Vision API...")
            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Extract all educational text from this textbook page. Preserve the logical reading order. Ignore decorative elements but include captions and diagram labels."},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/png;base64,{base64_image}"}
                            },
                        ],
                    }
                ],
                max_tokens=2000,
            )
            page_text = response.choices[0].message.content
            combined_text += page_text + "\n\n"
            print(f"[VISION-EXTRACT] Page {i+1} extracted successfully.")
            
            if status_query:
                progress_pct = 10 + int(((i + 1) / len(doc)) * 39)
                await db.chapter_status.update_one(
                    status_query,
                    {"$set": {"progress": progress_pct, "updated_at": datetime.now(timezone.utc)}}
                )
        
        doc.close()
        return combined_text
    except Exception as e:
        print(f"[VISION-EXTRACT] CRITICAL ERROR during vision extraction: {e}")
        return ""

def validate_fix_marks(paper: dict, required_total: int):
    if not isinstance(paper, dict):
        return paper
    sections = paper.get("sections", [])
    total = 0
    all_qs = []
    for sec in sections:
        if isinstance(sec, dict):
            m_per_q = sec.get("marks_per_question", 1)
            qs = sec.get("questions", [])
            for q in qs:
                if isinstance(q, dict):
                    q_m = q.get("marks", m_per_q)
                    total += q_m
                    all_qs.append(q)
    diff = required_total - total
    if diff != 0 and all_qs:
        all_qs[-1]["marks"] = max(1, all_qs[-1].get("marks", 1) + diff)
    return paper

def post_process_and_validate_paper(paper_json: dict, total_marks: int, std: int, subject: str) -> dict:
    if not isinstance(paper_json, dict):
        paper_json = {"sections": []}
    
    sections = paper_json.get("sections", [])
    if not isinstance(sections, list):
        sections = []
        paper_json["sections"] = sections
        
    global_qnum = 1
    
    for sec_idx, sec in enumerate(sections):
        if not isinstance(sec, dict): continue
        sname = str(sec.get("section") or sec.get("title") or chr(65 + sec_idx)).strip().upper()
        sec["section"] = sname
        
        marks_per_q = sec.get("marks_per_question", 1)
        try:
            marks_per_q = int(marks_per_q)
        except:
            marks_per_q = 1
        sec["marks_per_question"] = marks_per_q
        
        qs = sec.get("questions", [])
        if not isinstance(qs, list):
            qs = []
            sec["questions"] = qs
            
        cleaned_qs = []
        for q in qs:
            if isinstance(q, str):
                q = {"question": q, "type": "SHORT", "marks": marks_per_q}
            elif not isinstance(q, dict):
                continue
                
            q["marks"] = q.get("marks", marks_per_q)
            q["qnum"] = global_qnum
            global_qnum += 1
            
            qtext = str(q.get("question") or q.get("text") or "").strip()
            
            # Clean redundant prefixes like "Fill in the blank:", "True or False:", "Choose the correct answer:"
            qtext = re.sub(r'^\s*(Fill\s+in\s+the\s+blanks?|True\s+or\s+False|Choose\s+the\s+correct\s+(answer|option)|State\s+whether\s+True\s+or\s+False)[\s:-]*', '', qtext, flags=re.IGNORECASE)
            
            # Clean missing visual references
            qtext = re.sub(r'\(?\s*as shown in (the )?(figure|diagram|image|picture|graph|table)\s*\)?', '', qtext, flags=re.IGNORECASE)
            qtext = re.sub(r'Look at the (figure|diagram|image|picture|graph|table) (below|above) and\s*', '', qtext, flags=re.IGNORECASE)
            qtext = re.sub(r'Refer to the (figure|diagram|image|picture) (below|above) to\s*', '', qtext, flags=re.IGNORECASE)
            
            # Clean revealing theorem/criterion names from question text unless specifically asking to state or identify it
            if not re.search(r'which (similarity|congruence|theorem|criterion)|state the (similarity|congruence|theorem|criterion)|identify the (similarity|congruence|theorem|criterion)', qtext, flags=re.IGNORECASE):
                qtext = re.sub(r'^(Using|By|Applying)\s+(the\s+)?(AAA|SSS|SAS|AA|ASA|AAS|RHS|Pythagoras|Pythagorean|Basic Proportionality|Thales|intercept)\s*(criterion|theorem|rule|property)?[\s,:-]*', '', qtext, flags=re.IGNORECASE)
            
            if qtext and len(qtext) > 0 and qtext[0].islower():
                qtext = qtext[0].upper() + qtext[1:]
            
            q["question"] = qtext.strip()
            
            # Strip MCQ type completely and convert to direct text question
            qtype = str(q.get("type") or "").upper()
            if qtype == "MCQ":
                q["type"] = "VERYSHORT"
                q.pop("options", None)
            
            cleaned_qs.append(q)
            
        sec["questions"] = cleaned_qs

    paper_json = validate_fix_marks(paper_json, total_marks)
    return paper_json



@router.post("/textbook/upload-batch")
async def upload_chapter_endpoint(
    background_tasks: BackgroundTasks,
    board: str = Form(...),
    standard: str = Form(...),
    state: str = Form(...),
    subject: str = Form(...),
    chapter_name: str = Form(...),
    chapter_number: str = Form(...),
    textbook_name: Optional[str] = Form(None),
    category: Optional[str] = Form(None),
    publication_year: str = Form(...),
    force_vision: Optional[str] = Form(None),
    file: UploadFile = File(...),
    current_admin: dict = Depends(require_permission("Exams, Textbooks & Syllabus", "create"))
):
    """
    Handle single chapter PDF upload. Immediately saves metadata and triggers
    background processing (extraction + embedding).
    """
    try:
        if not file.filename.endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Only PDF files are allowed")

        # 1. Save PDF
        file_id = str(uuid.uuid4())
        filename = f"ch_{chapter_number}_{file_id}.pdf"
        file_path = os.path.join(UPLOAD_DIR, filename)

        with open(file_path, "wb") as f:
            f.write(await file.read())

        # 2. Prepare Chapter Record in 'textbook' collection
        textbook_query = {
            "board": board,
            "standard": standard,
            "state": state,
            "subject": subject,
            "publication_year": publication_year
        }

        if textbook_name and textbook_name.strip() and textbook_name.strip().lower() != "null":
            textbook_query["textbook_name"] = textbook_name.strip()
        else:
            textbook_query["textbook_name"] = None

        if category and category.strip() and category.strip().lower() != "null":
            textbook_query["category"] = category.strip()
        else:
            textbook_query["category"] = None

        full_chapter_title = f"{chapter_number} {chapter_name}".strip()

        # Update/Reset chapter status in parent textbook
        await db.textbook.update_one(
            textbook_query,
            {
                "$addToSet": {"chapters": full_chapter_title},
                "$setOnInsert": {
                    "created_at": datetime.now(timezone.utc),
                    "processed": True,
                    "status": "completed",
                    "progress": 100
                }
            },
            upsert=True
        )

        # 2.5 Initialize Chapter Status for UI Polling
        await db.chapter_status.update_one(
            {
                "board": board,
                "standard": standard,
                "state": state,
                "subject": subject,
                "textbook_name": textbook_query["textbook_name"],
                "publication_year": publication_year,
                "chapter_title": full_chapter_title
            },
            {
                "$set": {
                    "status": "processing",
                    "updated_at": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )

        activity_log = await db.admin_activity_logs.insert_one({
            "username": current_admin["sub"],
            "role": current_admin["role"],
            "action": "upload_textbook",
            "status": "processing",
            "details": f"Uploading textbook chapter {chapter_number}: {chapter_name} for Class {standard} {subject} ({board})",
            "timestamp": datetime.now(timezone.utc),
        })

        # 3. Queue Background Processing
        background_tasks.add_task(
            process_chapter_worker,
            textbook_query=textbook_query,
            full_chapter_title=full_chapter_title,
            file_path=file_path,
            original_filename=file.filename,
            initiated_by_username=current_admin["sub"],
            initiated_by_role=current_admin["role"],
            activity_log_id=str(activity_log.inserted_id),
            force_vision=(force_vision == "true")
        )

        return {
            "status": "processing",
            "message": f"Chapter '{full_chapter_title}' received. Processing started in background.",
        }
    except HTTPException as exc:
        await log_admin_activity(
            current_admin["sub"],
            current_admin["role"],
            "upload_textbook",
            f"Failed to upload textbook chapter {chapter_number}: {exc.detail}",
            status="failed",
        )
        raise
    except Exception as exc:
        await log_admin_activity(
            current_admin["sub"],
            current_admin["role"],
            "upload_textbook",
            f"Failed to upload textbook chapter {chapter_number}: {exc}",
            status="failed",
        )
        raise

async def process_chapter_worker(
    textbook_query,
    full_chapter_title,
    file_path,
    original_filename,
    initiated_by_username: str | None = None,
    initiated_by_role: str | None = None,
    activity_log_id: str | None = None,
    force_vision: bool = False
):
    """Background worker to extract text and generate embeddings for a single chapter."""
    status_query = {
        "board": textbook_query.get("board"),
        "standard": textbook_query.get("standard"),
        "state": textbook_query.get("state"),
        "subject": textbook_query.get("subject"),
        "textbook_name": textbook_query.get("textbook_name"),
        "publication_year": textbook_query.get("publication_year"),
        "chapter_title": full_chapter_title
    }
    try:
        print(f"[BG-CHAPTER] Processing: {full_chapter_title} ({original_filename})")
        
        # 1. Extract Text
        print(f"[BG-CHAPTER] Step 1: Extracting text (File: {file_path})")
        
        await db.chapter_status.update_one(
            status_query,
            {"$set": {"progress": 10, "updated_at": datetime.now(timezone.utc)}}
        )
        text_content = ""
        
        # Branching: Use Vision ONLY if explicitly forced by toggle
        standard_val = int(textbook_query.get("standard", 0))
        use_vision = force_vision
        
        if use_vision:
            print(f"[BG-CHAPTER] Force Vision Extraction toggle enabled. Using VISION-BASED extraction.")
            text_content = await extract_text_via_vision(file_path, status_query)
        else:
            print(f"[BG-CHAPTER] Using standard text extraction (pdfplumber)...")
            with pdfplumber.open(file_path) as pdf:
                total_pages = len(pdf.pages)
                for idx, page in enumerate(pdf.pages):
                    page_text = page.extract_text() or ""
                    # Filter fragmented lines
                    lines = page_text.split('\n')
                    cleaned_lines = [l.strip() for l in lines if l.strip() and not (len(l.strip()) < 3 and l.strip().isdigit())]
                    text_content += "\n".join(cleaned_lines) + "\n"
                    
                    # Update progress: 10% to 49%
                    progress_pct = 10 + int(((idx + 1) / total_pages) * 39)
                    await db.chapter_status.update_one(
                        status_query,
                        {"$set": {"progress": progress_pct, "updated_at": datetime.now(timezone.utc)}}
                    )
            
            text_content = normalize_text(text_content)

        if not text_content.strip():
            print(f"[BG-CHAPTER] ERROR: Extraction failed completely (No text from pdfplumber or vision).")
            await db.chapter_status.update_one(
                status_query,
                {"$set": {"status": "failed", "error": "No readable text found (PDF might be an image/scan). Try using an OCR-processed version.", "updated_at": datetime.now(timezone.utc)}}
            )
            return

        # 2. Get Textbook ID
        print(f"[BG-CHAPTER] Step 2: Retrieving textbook metadata...")
        textbook_doc = await db.textbook.find_one(textbook_query)
        if not textbook_doc:
            print(f"[BG-CHAPTER] Error: Textbook container not found for {textbook_query}")
            await db.chapter_status.update_one(
                status_query,
                {"$set": {"status": "failed", "error": "Textbook metadata not found", "updated_at": datetime.now(timezone.utc)}}
            )
            return
        textbook_id = str(textbook_doc["_id"])

        # 2.5. Determine Language based on Subject (Hindi -> hi, Malayalam -> ml, Others -> en)
        subject_name = textbook_query.get("subject", "")
        print(f"[BG-CHAPTER] Step 2.5: Determining language for subject '{subject_name}'...")
        detected_language = determine_language_from_subject(subject_name, text_content[:2000])
        print(f"[BG-CHAPTER] Subject '{subject_name}' -> Language set to '{detected_language}'")
        
        # Save detected language to chapter status
        await db.chapter_status.update_one(
            status_query,
            {"$set": {"detected_language": detected_language}}
        )

        # 3. Generate Embeddings & Save Passages
        print(f"[BG-CHAPTER] Step 3: Generating embeddings for {len(text_content)} characters...")
        
        await db.chapter_status.update_one(
            status_query,
            {"$set": {"progress": 50, "updated_at": datetime.now(timezone.utc)}}
        )
        
        PASSAGE_SIZE = 4000
        PASSAGE_OVERLAP = 400
        passages = []
        
        if len(text_content) <= PASSAGE_SIZE:
            passages.append(text_content)
        else:
            for i in range(0, len(text_content), PASSAGE_SIZE - PASSAGE_OVERLAP):
                passages.append(text_content[i:i + PASSAGE_SIZE])

        valid_docs = []
        embedding_errors = []   # Collect all error messages for reporting
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key or api_key == "sk-placeholder":
            err_msg = "OPENAI_API_KEY is not configured in .env. Cannot generate text embeddings — please set a valid OpenAI API key and re-upload."
            print(f"[BG-CHAPTER] WARNING: {err_msg}")
            await db.chapter_status.update_one(
                status_query,
                {"$set": {"status": "failed", "error": err_msg, "updated_at": datetime.now(timezone.utc)}}
            )
            if activity_log_id and initiated_by_username and initiated_by_role:
                await db.admin_activity_logs.update_one(
                    {"_id": ObjectId(activity_log_id)},
                    {"$set": {"status": "failed", "details": f"Failed to upload textbook chapter {full_chapter_title}: {err_msg}"}}
                )
            return
        else:
            for p_idx, passage in enumerate(passages):
                try:
                    emb = await client.embeddings.create(model="text-embedding-3-large", input=passage)
                    vector = emb.data[0].embedding
                    
                    # Log usage
                    if hasattr(emb, 'usage') and emb.usage:
                        from app.utils.ai_usage_logger import log_ai_usage
                        await log_ai_usage("ADMIN", "Chapter Upload - Embedding", "text-embedding-3-large", emb.usage)
                    
                    valid_docs.append({
                        "textbook_id": textbook_id,
                        "board": textbook_query["board"],
                        "standard": textbook_query["standard"],
                        "state": textbook_query["state"],
                        "subject": textbook_query["subject"],
                        "publication_year": textbook_query.get("publication_year"),
                        "chapter_title": full_chapter_title,
                        "content": passage.strip(),
                        "passage_index": p_idx,
                        "vector": vector,
                        "detected_language": detected_language,
                        "created_at": datetime.now(timezone.utc),
                    })
                    
                    # Update progress percentage (scale 50% to 99%)
                    progress_pct = 50 + int(((p_idx + 1) / len(passages)) * 49)
                    await db.chapter_status.update_one(
                        status_query,
                        {"$set": {"progress": progress_pct, "updated_at": datetime.now(timezone.utc)}}
                    )
                except Exception as e:
                    err_str = str(e)
                    embedding_errors.append(err_str)
                    print(f"[BG-CHAPTER] Embedding error [P{p_idx}]: {err_str}")

        # --- Graceful failure: detect why ALL passages failed ---
        if not valid_docs and embedding_errors:
            first_error = embedding_errors[0]
            # Identify common failure reasons and produce a human-readable message
            if "credit_balance_exhausted" in first_error or "insufficient_quota" in first_error:
                friendly_error = (
                    "⚠️ OpenAI Credits Exhausted: Your OpenAI API account has no remaining credits. "
                    "Please top up your balance at https://platform.openai.com/settings/organization/billing "
                    "and then re-upload this chapter."
                )
            elif "invalid_api_key" in first_error or "Incorrect API key" in first_error:
                friendly_error = (
                    "🔑 Invalid OpenAI API Key: The API key in your .env file is incorrect or has been revoked. "
                    "Please set a valid OPENAI_API_KEY and restart the server."
                )
            elif "RateLimitError" in first_error or "rate_limit" in first_error:
                friendly_error = (
                    "⏳ OpenAI Rate Limit Hit: Too many requests were sent in a short time. "
                    "Please wait a few minutes and try re-uploading."
                )
            elif "Connection" in first_error or "timeout" in first_error.lower():
                friendly_error = (
                    "🌐 Network Error: Could not reach the OpenAI API. "
                    "Please check your internet connection and re-upload."
                )
            else:
                friendly_error = f"Embedding generation failed for all passages. Reason: {first_error}"

            print(f"[BG-CHAPTER] FATAL: All {len(passages)} passages failed to embed. Marking as failed.")
            await db.chapter_status.update_one(
                status_query,
                {"$set": {"status": "failed", "error": friendly_error, "updated_at": datetime.now(timezone.utc)}}
            )
            if activity_log_id and initiated_by_username and initiated_by_role:
                await db.admin_activity_logs.update_one(
                    {"_id": ObjectId(activity_log_id)},
                    {"$set": {"status": "failed", "details": f"Failed to upload textbook chapter {full_chapter_title}: {friendly_error}"}}
                )
            return

        if valid_docs:
            # Atomic update: clear old and insert new
            await db.textbook_chapters.delete_many({
                "textbook_id": textbook_id,
                "chapter_title": full_chapter_title
            })
            await db.textbook_chapters.insert_many(valid_docs)
            await db.chapter_status.update_one(
                status_query,
                {"$set": {"status": "completed", "progress": 100, "updated_at": datetime.now(timezone.utc)}}
            )
            if activity_log_id and initiated_by_username and initiated_by_role:
                await db.admin_activity_logs.update_one(
                    {"_id": ObjectId(activity_log_id)},
                    {"$set": {"status": "completed", "details": f"Uploaded textbook chapter {full_chapter_title} for {textbook_query['subject']} ({textbook_query['board']})"}}
                )
            print(f"[BG-CHAPTER] SUCCESS: '{full_chapter_title}' processed with {len(valid_docs)} passages.")

    except Exception as e:
        print(f"[BG-CHAPTER] CRITICAL WORKER ERROR: {e}")
        await db.chapter_status.update_one(
            status_query,
            {"$set": {"status": "failed", "error": str(e), "updated_at": datetime.now(timezone.utc)}}
        )
        if activity_log_id and initiated_by_username and initiated_by_role:
            await db.admin_activity_logs.update_one(
                {"_id": ObjectId(activity_log_id)},
                {"$set": {"status": "failed", "details": f"Failed to upload textbook chapter {full_chapter_title}: {e}"}}
            )
    finally:
        # Auto-Cleanup: Delete the PDF after processing (success or failure)
        file_abspath = os.path.abspath(file_path)
        print(f"[BG-DEBUG] Checking file for cleanup: {file_abspath}")
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
                print(f"[BG-DEBUG] Cleanup SUCCESS: Deleted temporary file {file_path}")
            except Exception as e:
                print(f"[BG-DEBUG] Cleanup FAILED: Could not delete {file_path}. Error: {e}")
        else:
            print(f"[BG-DEBUG] Cleanup SKIPPED: File already gone or doesn't exist at {file_path}")
        
        print(f"[BG-DEBUG] Worker finished for {full_chapter_title}")

# LEGACY TEXTBOOK SPLITTER REMOVED - Using Per-Chapter Uploads

# --------------------------
# ROUTES - STANDARDS / SUBJECTS / CHAPTERS
# --------------------------

def build_board_filter(board: Optional[str]) -> dict:
    if not board or not board.strip():
        return {}
    b = board.strip()
    if b.upper() in ["NCERT", "CBSE"]:
        return {
            "$or": [
                {"board": {"$regex": "^(NCERT|CBSE)$", "$options": "i"}},
                {"category": {"$regex": "^NCERT$", "$options": "i"}}
            ]
        }
    elif b.upper() in ["SCERT", "STATE", "KERALA"]:
        return {
            "$or": [
                {"board": {"$regex": "^(SCERT|State)$", "$options": "i"}},
                {"category": {"$regex": "^SCERT$", "$options": "i"}}
            ]
        }
    else:
        return {
            "$or": [
                {"board": {"$regex": f"^{re.escape(b)}$", "$options": "i"}},
                {"category": {"$regex": f"^{re.escape(b)}$", "$options": "i"}}
            ]
        }

@router.get("/standards")
async def get_standards(board: Optional[str] = Query(None)):
    query = build_board_filter(board)
    base_comp_filter = {
        "$and": [
            {"module_type": {"$ne": "competitive_exam"}},
            {"exam_name": {"$in": [None, ""]}}
        ]
    }
    if query:
        query = {"$and": [query, base_comp_filter]}
    else:
        query = base_comp_filter
    standards_tb, standards_tc = await asyncio.gather(
        db.textbook.distinct("standard", query),
        db.textbook_chapters.distinct("standard", query),
    )
    standards = list(set([str(s) for s in (standards_tb + standards_tc) if s]))
    try:
        standards_sorted = sorted(standards, key=lambda x: int(x))
    except:
        standards_sorted = sorted(standards)
    return {"standards": standards_sorted}

@router.get("/subjects/{standard}")
async def get_subjects(standard: str, board: Optional[str] = Query(None)):
    query = {"standard": str(standard)}
    board_filter = build_board_filter(board)
    if board_filter:
        query.update(board_filter)
    subjects_tb, subjects_tc = await asyncio.gather(
        db.textbook.distinct("subject", query),
        db.textbook_chapters.distinct("subject", query),
    )
    subjects = sorted(list(set([s for s in (subjects_tb + subjects_tc) if s])))
    return {"subjects": subjects}

def natural_sort_key(s):
    import re
    if not s:
        return []
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]

@router.get("/chapters/{standard}/{subject}")
async def get_chapters(standard: str, subject: str, board: Optional[str] = Query(None)):
    query = {"standard": str(standard), "subject": subject, "processed": True}
    board_filter = build_board_filter(board)
    if board_filter:
        query.update(board_filter)
    
    chapter_set = []
    docs = await db.textbook.find(query).to_list(None)
    for d in docs:
        chs = d.get("chapters")
        if isinstance(chs, list):
            for c in chs:
                if c and c not in chapter_set:
                    chapter_set.append(c)
                    
    ch_query = {"standard": str(standard), "subject": subject}
    if board_filter:
        ch_query.update(board_filter)
    ch_docs = await db.textbook_chapters.find(ch_query).to_list(None)
    for cd in ch_docs:
        title = cd.get("chapter_title")
        if title and title not in chapter_set:
            chapter_set.append(title)
            
    chapter_set = sorted(chapter_set, key=natural_sort_key)
    return {"chapters": chapter_set}
    
@router.get("/chapter-status", dependencies=[Depends(require_permission("Exams, Textbooks & Syllabus", "read"))])
async def get_chapter_status(
    board: str,
    standard: str,
    state: str,
    subject: str,
    chapter_title: str,
    publication_year: Optional[str] = None,
    textbook_name: Optional[str] = None
):
    """Check the processing status of a specific chapter."""
    query = {
        "board": board,
        "standard": standard,
        "state": state,
        "subject": subject,
        "chapter_title": chapter_title
    }
    
    if publication_year:
        query["publication_year"] = publication_year

    if textbook_name and textbook_name.strip() and textbook_name.strip().lower() != "null":
        query["textbook_name"] = textbook_name.strip()
    else:
        query["textbook_name"] = None
        
    status_doc = await db.chapter_status.find_one(query)
    
    if not status_doc:
        return {"status": "not_found"}
        
    return {
        "status": status_doc.get("status"),
        "error": status_doc.get("error"),
        "progress": status_doc.get("progress", 0),
        "updated_at": status_doc.get("updated_at")
    }

# --------------------------
# ROUTES - TEXTBOOK & CHAPTER MANAGEMENT
# --------------------------

@router.get("/textbooks", dependencies=[Depends(require_permission("Exams, Textbooks & Syllabus", "read"))])
async def get_all_textbooks(include_competitive: bool = Query(False)):
    """Fetch all uploaded regular/school textbooks and their generated chapters (excludes competitive exams)."""
    query = {}
    if not include_competitive:
        query = {
            "$and": [
                {"module_type": {"$ne": "competitive_exam"}},
                {"exam_name": {"$in": [None, ""]}}
            ]
        }
    textbooks = await db.textbook.find(query).sort("created_at", -1).to_list(None)
    for t in textbooks:
        t["_id"] = str(t["_id"])
        if "created_at" in t:
            t["created_at"] = to_ist_iso(t["created_at"])
        if isinstance(t.get("chapters"), list):
            t["chapters"] = sorted(t["chapters"], key=natural_sort_key)
    return {"textbooks": textbooks}

@router.put("/textbook/{textbook_id}")
async def update_textbook(textbook_id: str, request: Request, current_admin: dict = Depends(require_permission("Exams, Textbooks & Syllabus", "update"))):
    """Edit textbook metadata and cascade updates."""
    data = await request.json()
    textbook = await db.textbook.find_one({"_id": ObjectId(textbook_id)})
    if not textbook:
        raise HTTPException(status_code=404, detail="Textbook not found")
        
    update_data = {}
    for key in ["board", "standard", "state", "subject", "category", "publication_year", "textbook_name"]:
        if key in data:
            val = data[key].strip() if isinstance(data[key], str) else data[key]
            if val and str(val).lower() != "null":
                update_data[key] = val
            else:
                update_data[key] = None
                
    if update_data:
        # Update textbook
        await db.textbook.update_one({"_id": ObjectId(textbook_id)}, {"$set": update_data})
        
        # Update textbook_chapters
        await db.textbook_chapters.update_many(
            {"textbook_id": str(textbook_id)}, 
            {"$set": update_data}
        )
        
        # Update chapter_status using old metadata signature
        old_query = {
            "board": textbook.get("board"),
            "standard": textbook.get("standard"),
            "state": textbook.get("state"),
            "subject": textbook.get("subject"),
            "publication_year": textbook.get("publication_year"),
            "textbook_name": textbook.get("textbook_name")
        }
        await db.chapter_status.update_many(old_query, {"$set": update_data})
        
        await log_admin_activity(
            current_admin["sub"],
            current_admin["role"],
            "edit_textbook",
            f"Updated textbook {textbook_id} metadata",
            status="success"
        )
        
    return {"status": "success", "message": "Textbook updated successfully"}

@router.delete("/textbook/{textbook_id}/chapter/{chapter_name}", dependencies=[Depends(require_permission("Exams, Textbooks & Syllabus", "delete"))])
async def delete_textbook_chapter(textbook_id: str, chapter_name: str):
    """Delete a specific chapter and all its extracted passages and status from a textbook."""
    textbook = await db.textbook.find_one({"_id": ObjectId(textbook_id)})
    if not textbook:
        raise HTTPException(status_code=404, detail="Textbook not found")
        
    # Delete passages and vectors from textbook_chapters collection
    del_result = await db.textbook_chapters.delete_many({
        "$or": [
            {"textbook_id": str(textbook_id), "chapter_title": chapter_name},
            {
                "board": textbook.get("board"),
                "standard": str(textbook.get("standard")),
                "subject": textbook.get("subject"),
                "chapter_title": chapter_name
            }
        ]
    })

    # Delete chapter processing status
    await db.chapter_status.delete_many({
        "$or": [
            {"textbook_id": str(textbook_id), "chapter_title": chapter_name},
            {
                "board": textbook.get("board"),
                "standard": str(textbook.get("standard")),
                "subject": textbook.get("subject"),
                "chapter_title": chapter_name
            }
        ]
    })

    # Remove chapter from the textbook's chapter list
    await db.textbook.update_one(
        {"_id": ObjectId(textbook_id)},
        {"$pull": {"chapters": chapter_name}}
    )
    
    return {
        "status": "success", 
        "message": f"Deleted chapter '{chapter_name}' and its extracted content successfully",
        "deleted_passages_count": del_result.deleted_count
    }

@router.delete("/textbook/{textbook_id}", dependencies=[Depends(require_permission("Exams, Textbooks & Syllabus", "delete"))])
async def delete_textbook(textbook_id: str):
    """Delete an entire textbook and all its associated chapters, passages, vectors, syllabus, generated question papers, tasks, and PDFs."""
    if not ObjectId.is_valid(textbook_id):
        raise HTTPException(status_code=400, detail="Invalid textbook ID format")

    textbook = await db.textbook.find_one({"_id": ObjectId(textbook_id)})
    if not textbook:
        raise HTTPException(status_code=404, detail="Textbook not found")

    tb_board = textbook.get("board")
    tb_std = str(textbook.get("standard") or "")
    tb_state = textbook.get("state")
    tb_subject = textbook.get("subject")

    tb_scope_or = [
        {"textbook_id": str(textbook_id)},
        {
            "board": tb_board,
            "standard": tb_std,
            "state": tb_state,
            "subject": tb_subject,
        },
    ]

    # 1. Delete all extracted passages and vectors from db.textbook_chapters
    del_result = await db.textbook_chapters.delete_many({"$or": tb_scope_or})

    # 2. Delete all chapter processing status entries
    await db.chapter_status.delete_many({"$or": tb_scope_or})

    # 3. Delete extracted syllabus entries for this board/standard/subject
    await db.syllabus.delete_many({
        "board": tb_board,
        "standard": tb_std,
        "subject": tb_subject,
    })

    # 4. Find and delete all generated question papers (and their PDF files on disk) for this textbook
    paper_match_clauses = [
        {"textbook_id": str(textbook_id)},
        {"paper.standard": tb_std, "paper.subject": tb_subject},
        {"standard": tb_std, "subject": tb_subject},
    ]
    if tb_board:
        paper_query = {
            "$and": [
                {"$or": paper_match_clauses},
                {
                    "$or": [
                        {"paper.board": tb_board},
                        {"board": tb_board},
                        {"paper.board": {"$exists": False}, "board": {"$exists": False}},
                    ]
                },
            ]
        }
    else:
        paper_query = {"$or": paper_match_clauses}

    related_papers = await db.generated_papers.find(paper_query).to_list(length=None)
    deleted_paper_ids = []
    deleted_task_ids = set()
    for pdoc in related_papers:
        deleted_paper_ids.append(str(pdoc["_id"]))
        paper_obj = pdoc.get("paper") if isinstance(pdoc.get("paper"), dict) else {}
        if paper_obj.get("paper_id"):
            deleted_paper_ids.append(str(paper_obj["paper_id"]))
        if pdoc.get("task_id"):
            deleted_task_ids.add(str(pdoc["task_id"]))

        # Remove generated PDF file(s) from disk
        candidate_pdfs = []
        if pdoc.get("pdf_path"):
            candidate_pdfs.append(pdoc["pdf_path"])
        if paper_obj.get("paper_id"):
            candidate_pdfs.append(f"{GENERATED_PDF_DIR}/{paper_obj['paper_id']}.pdf")
        for pdf_file in candidate_pdfs:
            try:
                if pdf_file and os.path.exists(pdf_file):
                    os.remove(pdf_file)
            except Exception as pdf_err:
                logger.warning("Failed to remove generated paper PDF %s: %s", pdf_file, pdf_err)

    del_papers_res = await db.generated_papers.delete_many(paper_query)

    # 5. Delete related question generation tasks
    task_or = [{"standard": tb_std, "subject": tb_subject}]
    if deleted_task_ids:
        valid_task_oids = [ObjectId(tid) for tid in deleted_task_ids if ObjectId.is_valid(tid)]
        if valid_task_oids:
            task_or.append({"_id": {"$in": valid_task_oids}})
    await db.question_tasks.delete_many({"$or": task_or})

    # 6. Delete related exam evaluations referencing deleted papers
    if deleted_paper_ids:
        await db.evaluations.delete_many({"paper_id": {"$in": deleted_paper_ids}})

    # 7. Remove the textbook's own uploaded PDF if present on disk
    for tb_path_key in ("pdf_path", "file_path"):
        tb_file = textbook.get(tb_path_key)
        if tb_file and os.path.exists(tb_file):
            try:
                os.remove(tb_file)
            except Exception as tb_err:
                logger.warning("Failed to remove textbook file %s: %s", tb_file, tb_err)

    # 8. Delete the main textbook document
    await db.textbook.delete_one({"_id": ObjectId(textbook_id)})

    return {
        "status": "success",
        "message": f"Deleted textbook '{textbook_id}' and all related content successfully",
        "deleted_passages_count": del_result.deleted_count,
        "deleted_papers_count": del_papers_res.deleted_count,
    }

# --------------------------
# ROUTES - QUESTION GENERATION
# --------------------------

@router.post("/generate-questions")
async def generate_questions_trigger(
    payload: dict = Body(...),
    current_admin: dict = Depends(require_permission("Exams, Textbooks & Syllabus", "create"))
):
    try:
        standard = payload.get("standard")
        subject = payload.get("subject")
        chapters = payload.get("chapters", [])
        board = payload.get("board") or payload.get("curriculum") or "SCERT"
        # Align with question_generation.html payload keys: paper_count, total_marks
        papers = int(payload.get("paper_count") or payload.get("papers") or 1)
        marks = int(payload.get("total_marks") or payload.get("marks") or payload.get("TotalMarks") or 50)
        time_limit = payload.get("time_limit") or payload.get("time")

        if not standard or not subject or not chapters:
            raise HTTPException(status_code=400, detail="standard, subject and chapters are required")

        task_doc = {
            "board": board,
            "standard": standard,
            "subject": subject,
            "chapters": chapters,
            "papers": papers,
            "marks": marks,
            "time_limit": time_limit, # Save user's selected time
            "status": "queued",
            "progress": 0,
            "created_at": datetime.now(timezone.utc)
        }
        result = await db.question_tasks.insert_one(task_doc)
        task_oid = str(result.inserted_id)

        activity_log = await db.admin_activity_logs.insert_one({
            "username": current_admin["sub"],
            "role": current_admin["role"],
            "action": "generate_questions",
            "status": "processing",
            "details": f"Generating {papers} question paper(s) of {marks} marks for Class {standard} {subject}",
            "task_id": task_oid,
            "timestamp": datetime.now(timezone.utc)
        })

        asyncio.create_task(generate_questions_worker(task_oid, str(activity_log.inserted_id)))
        return {"status": "started", "task_id": task_oid}
    except HTTPException as exc:
        await log_admin_activity(
            current_admin["sub"],
            current_admin["role"],
            "generate_questions",
            f"Failed to generate questions for Class {payload.get('standard')} {payload.get('subject')}: {exc.detail}",
            status="failed",
        )
        raise
    except Exception as exc:
        await log_admin_activity(
            current_admin["sub"],
            current_admin["role"],
            "generate_questions",
            f"Failed to generate questions for Class {payload.get('standard')} {payload.get('subject')}: {exc}",
            status="failed",
        )
        raise



async def generate_questions_worker(task_id: str, activity_log_id: str | None = None):
    # Query using _id
    task = await db.question_tasks.find_one({"_id": ObjectId(task_id)})
    if not task:
        return

    await db.question_tasks.update_one(
        {"_id": ObjectId(task_id)},
        {"$set": {"status": "running", "progress": 5}}
    )

    std = int(task["standard"])
    total_marks = int(task["marks"])
    chapters = task["chapters"]
    subject = task["subject"]
    papers = task["papers"]
    board = task.get("board") or "SCERT"

    allowed_types, sections = get_exam_structure(std, total_marks)
    generated_ids = []

    # --- RAG: Fetch Chapter Content ---
    print(f"[BG-GEN] Step 1: Fetching chapter content from database for Board '{board}' (RAG)...")
    rag_query = {
        "standard": str(std),
        "subject": subject,
        "chapter_title": {"$in": chapters}
    }
    board_filter = build_board_filter(board)
    if board_filter:
        rag_query.update(board_filter)

    chapter_docs = await db.textbook_chapters.find(rag_query).sort("passage_index", 1).to_list(None)

    # Determine overall language based on Subject (Hindi -> hi, Malayalam -> ml, Others -> en)
    majority_lang = determine_language_from_subject(subject)
    print(f"[BG-GEN] Subject '{subject}' -> Determined overall generation language: '{majority_lang}'")

    # Group passages by chapter title
    chapter_content_map = {}
    for doc in chapter_docs:
        title = doc.get("chapter_title")
        content = doc.get("content", "")
        vector = doc.get("vector", [])
        if title not in chapter_content_map:
            chapter_content_map[title] = []
        # Store both content and vector
        chapter_content_map[title].append({"content": content, "vector": vector})

    # Helper for Python-based Cosine Similarity
    import numpy as np
    def cosine_similarity(v1, v2):
        if not v1 or not v2: return 0.0
        return np.dot(v1, v2) / (np.linalg.norm(v1) * np.linalg.norm(v2))

    used_questions = []  # Accumulate all questions used across papers to avoid repetition

    try:
        for p in range(papers):
            section_text = "\n".join([f"Section {key}: {val[0]} mark questions × {val[1]}" for key, val in sections.items()])

            # Build the exclusion block — grows with each paper generated
            if used_questions:
                exclusion_block = (
                    "\n### PREVIOUSLY USED QUESTIONS (DO NOT REPEAT OR REPHRASE ANY OF THESE) ###\n"
                    + "\n".join(f"- {q}" for q in used_questions)
                    + "\n### END EXCLUSION LIST ###\n"
                    + "\nIMPORTANT: Every question in this paper MUST be completely different in both topic angle and phrasing from the above list.\n"
                )
            else:
                exclusion_block = ""
                
            # --- ITERATIVE CONCEPT EXHAUSTION (DYNAMIC SEMANTIC SEARCH) ---
            context_text = ""
            for title, passages_data in chapter_content_map.items():
                total_passages = len(passages_data)
                
                if total_passages <= 10:
                    selected_passages_texts = [p["content"] for p in passages_data]
                    strategy = "ALL_PASSAGES (Short Chapter)"
                else:
                    strategy = f"SEMANTIC_SEARCH_TOP_10_ITERATION_{p+1}"
                    # Evolve the query based on the paper index
                    if p == 0:
                        synthetic_query = f"Core concepts, important definitions, main historical events, standard formulas, and comprehensive summary of chapter: {title}"
                    elif p == 1:
                        synthetic_query = f"Secondary topics, nuanced edge cases, minor definitions, and application examples of chapter: {title}"
                    else:
                        synthetic_query = f"Obscure facts, deep corners, minor historical figures, complex tricky application examples, and rarely tested areas of chapter: {title}"
                        
                    try:
                        emb_res = await client.embeddings.create(model="text-embedding-3-large", input=synthetic_query)
                        query_vector = emb_res.data[0].embedding
                        if hasattr(emb_res, 'usage') and emb_res.usage:
                            from app.utils.ai_usage_logger import log_ai_usage
                            await log_ai_usage("ADMIN", "Question Gen - Context Search", "text-embedding-3-large", emb_res.usage)
                        
                        scored_passages = []
                        for passage in passages_data:
                            score = cosine_similarity(query_vector, passage["vector"])
                            scored_passages.append((score, passage["content"]))
                            
                        scored_passages.sort(key=lambda x: x[0], reverse=True)
                        selected_passages_texts = [content for score, content in scored_passages[:10]]
                    except Exception as e:
                        print(f"[DEBUG] Semantic Search Failed for {title}, iteration {p+1}: {e}")
                        step = max(1, total_passages // 10)
                        selected_passages_texts = [psg["content"] for psg in passages_data[::step][:10]]
                        strategy = f"FALLBACK_UNIFORM_SAMPLING_LIMIT_10"
                
                print(f"[DEBUG] Paper {p+1} - Strategy: {strategy} for chapter: {title}")
                chapter_text = "\n".join(selected_passages_texts)
                context_text += f"\n=== CHAPTER: {title} ===\n{chapter_text}\n"

            # Extract board (SCERT/NCERT) if available, defaulting to SCERT
            board = task.get("board") or (chapter_docs[0].get("board") if chapter_docs else None) or "SCERT"

            # Prepare dynamic sections JSON block for the prompt
            sections_list = []
            for name, val in sections.items():
                sections_list.append(f'{{"section": "{name}", "marks_per_question": {val[0]}, "questions": []}}')
            sections_json_block = ",\n    ".join(sections_list)

            # Determine Peer/Pedagogy Prompt based on Standard
            if std <= 5:
                pedagogy_prompt = PRIMARY_PEDAGOGY_PROMPT
            elif std <= 8:
                pedagogy_prompt = MIDDLE_SCHOOL_PEDAGOGY_PROMPT
            elif std <= 10:
                pedagogy_prompt = SECONDARY_PEDAGOGY_PROMPT
            else:
                pedagogy_prompt = HIGHER_SECONDARY_PEDAGOGY_PROMPT

            print(f"[BG-GEN] Step 2: Generating Paper {p+1} via OpenAI (Standard {std} mode, Language: {majority_lang}, Board: {board})...")
            
            lang_instruction = ""
            if majority_lang == "ml":
                lang_instruction = """പരീക്ഷാ ചോദ്യപേപ്പർ തയ്യാറാക്കുന്നതിൽ ഉയർന്ന പരിചയമുള്ള ഒരു മലയാളം അധ്യാപകനായി പ്രവർത്തിക്കുക:
- ചോദ്യങ്ങളും ഓപ്ഷനുകളും ഉത്തരങ്ങളും പൂർണ്ണമായും സ്വാഭാവികവും വ്യാകരണപരമായി ശരിയുമായ മലയാളത്തിൽ എഴുതുക.
- നൽകിയിരിക്കുന്ന പാഠഭാഗത്തെ (Textbook Content) അടിസ്ഥാനമാക്കി മാത്രമേ ചോദ്യങ്ങൾ നിർമ്മിക്കാവൂ.
- അനാവശ്യമായ ഇംഗ്ലീഷ് വാക്കുകളോ അപൂർണ്ണമായ വാക്യങ്ങളോ ഒഴിവാക്കുക."""
            elif majority_lang == "hi":
                lang_instruction = """परीक्षा के लिए एक पेशेवर प्रश्नपत्र निर्माता के रूप में कार्य करें:
- सभी प्रश्नों, विकल्पों और उत्तरों को विशुद्ध एवं व्याकरणिक रूप से सही हिन्दी में लिखें।
- केवल प्रदान किए गए पाठ से ही प्रश्न बनाएँ।
- अंग्रेजी शब्दों का प्रयोग न करें।"""
            else:
                lang_instruction = """Follow English language rules:
- All questions, options, and answers must be in clean, grammatically accurate English based strictly on the textbook content."""

            prompt = f"""You are an experienced school teacher, master examination controller, and professional question-paper setter.

Your task is to generate a high-quality, flawless question paper for the specified BOARD/CURRICULUM, CLASS, SUBJECT, CHAPTERS, and TOTAL MARKS.

### EXAM DETAILS
Board/Curriculum: {board}
Class/Standard: {std}
Subject: {subject}
Selected Chapters: {', '.join(chapters)}
Total Marks: {total_marks}
Paper Number: {p + 1} of {papers}

### LANGUAGE REQUIREMENT
{lang_instruction}

### IMPORTANT CURRICULUM RULE
The student follows the specified curriculum: {board}.
- If Board/Curriculum is NCERT, generate questions strictly from the supplied NCERT textbook content.
- If Board/Curriculum is SCERT, generate questions strictly from the supplied SCERT textbook content.
- NEVER mix NCERT and SCERT content.
- Do not use content from another board, curriculum, class, or textbook.
- The supplied textbook content is the PRIMARY and AUTHORITATIVE source for question generation.
- Do not invent facts, definitions, formulas, examples, characters, events, terminology, diagrams, or concepts that are not supported by the supplied textbook content.

### TEACHER ROLE & PEDAGOGY RULES
{pedagogy_prompt}

### CRITICAL QUESTION PAPER DIRECTIVES (MUST FOLLOW ALL) ###

1. AVOID DUPLICATE QUESTIONS & REPEATED SCENARIOS:
   - Do NOT repeat the same question, scenario, numerical values, or substantially similar question in different sections.
   - Section D/E MUST NOT repeat questions or scenarios from Section A, B, or C.
   - DO NOT repeat specific real-life scenarios anywhere in the paper. Scenarios like horse grazing in a meadow, car wipers sweeping area, umbrella ribs, lighthouse warning ships, round table cover with 6 designs, or circle segment area calculations MUST NOT be used more than once across the entire paper.
   - If a concept (e.g. area of a sector/segment) is tested in Section C, Section D MUST test an entirely different topic (e.g. volume/surface area of combined solids, proofs, or higher-level applications).

2. AVOID SAME-SKILL REPETITION:
   - Do NOT ask multiple questions that test exactly the same formula or skill. Avoid repeating basic area calculations or direct formula recall. Each question must assess a distinct learning objective.

3. ENSURE STRICT DIFFICULTY PROGRESSION:
   - Questions must become progressively more complex from Section A → Section B → Section C → Section D (→ Section E).
   - Section A (1-mark): Basic knowledge, recall, direct understanding, single-step response.
   - Section B (2-marks): Short explanation, simple application, 1-2 logical steps.
   - Section C (3-marks): Multi-step application, problem solving, interpretation, 2-3 logical steps.
   - Section D/E (4-5 marks): Higher-Order Thinking Skills (HOTS), multi-step reasoning, geometric proofs, analysis, or complex synthesis requiring 3-4 distinct steps. A 5-mark question MUST NOT simply be a longer version of a 3-mark question!

4. ENSURE SUFFICIENT & UNAMBIGUOUS INFORMATION:
   - Every question must contain all information required to solve it uniquely.
   - Never create ambiguous questions (e.g., asking for the area of a "design" without specifying its exact shape, radius, central angle, or side length).
   - Wording must be unambiguous: explicitly state whether major/minor sector or major/minor segment is meant!

5. FIX DIAGRAM & VISUAL REFERENCES:
   - NEVER write "as shown in the figure", "look at the diagram below", or refer to a visual unless that visual is explicitly provided in the textbook content.
   - If visual images are unavailable, write complete text-based questions with all measurements and geometric properties explicitly stated.

6. REMOVE UNNECESSARY INFORMATION:
   - Do not include extraneous, irrelevant information that is unnecessary for solving the question.

7. BALANCE QUESTION TYPES:
   - Maintain an appropriate balance of conceptual, computational, application-based, reasoning, proof/derivation, and higher-order questions suitable for Class {std} {subject}.

8. NO MULTIPLE CHOICE QUESTIONS (MCQ):
   - DO NOT generate Multiple Choice Questions (MCQ). Generate direct, text-based questions such as Very Short Answer, Short Answer, Fill in the Blanks, True/False, or Essay questions.

9. INTERNAL CHOICE / OR QUESTIONS:
   - Where internal choices are provided in 4-mark or 5-mark sections, format them clearly with "OR" between choices and ensure both options have equivalent marks and difficulty.

10. EXACT MARKS DISTRIBUTION & SECTION HEADINGS:
    - Every section must clearly state its name, question count, marks per question, and section total marks (e.g. "Section A (8 × 1 = 8 Marks)").
    - The sum of marks of all questions across all sections MUST EXACTLY equal {total_marks}.

11. DO NOT REVEAL THE NAME OF MATHEMATICAL CRITERIA, THEOREMS, OR METHODS IN QUESTION STEMS:
    - Do NOT explicitly reveal the name of a mathematical criterion, theorem, or method (e.g., "Using the AAA criterion", "Using SSS similarity", "Using the SAS criterion", "Using the AA criterion", "Using Pythagoras theorem", "Using Thales theorem") in an application or proof question unless the question specifically asks students to identify or state it.
    - Provide the mathematical conditions (side lengths, ratios, angles, parallel lines, etc.) and ask the student to determine whether the triangles/shapes are similar or solve for required values and justify their answer.
    - NEVER use leading labels or prefixes like "Using the AAA criterion...", "Using the SSS criterion...", "Using SAS criterion...", or "Using AA criterion..." in application/proof questions.

12. STRICT RELEVANCE TO SELECTED CHAPTER/TOPIC:
    - Every question MUST be strictly relevant to the selected chapters ({', '.join(chapters)}).
    - Do NOT include questions testing unrelated topics (such as Pythagoras theorem, perimeter, or basic angle classification) UNLESS those topics are explicitly part of the selected textbook chapter content.

13. MATCH DIFFICULTY STRICTLY TO MARKS:
    - 1 mark: Short response, direct recall, single-step response.
    - 2 marks: Brief explanation or simple calculation (1-2 steps).
    - 3 marks: Meaningful calculation, multi-step reasoning, or short proof.
    - 5 marks: Multi-step proof, derivation, or complex application requiring 3-4 distinct steps. NEVER assign 5 marks to a question solvable using one simple calculation!

14. AVOID EXCESSIVE DEFINITION RECALL & REPETITION ACROSS SECTIONS:
    - Section A may contain basic definitions, terminology, formulas, and theorem identification.
    - Sections B–D (and E) MUST increasingly test understanding, application, reasoning, calculations, and multi-step proofs.
    - Do NOT repeat the same concept unnecessarily across sections. If a theorem/criterion is recalled in Section A, test a completely different application or distinct topic in later sections.

### MULTIPLE PAPERS
This is Paper {p + 1} of {papers}. Every paper must contain fresh, non-duplicate questions.
{exclusion_block}

### TEXTBOOK SOURCE MATERIAL
Use ONLY the following supplied textbook/RAG content:
{context_text}

### QUESTION TYPE JSON STRUCTURES ###
- TRUEFALSE: {{ "question": "...", "type": "TRUEFALSE", "answer": "True" }}
- FILLINTHEBLANKS: {{ "question": "The ___ is blue.", "type": "FILLINTHEBLANKS", "answer": "sky" }}
- MATCHTHEFOLLOWING: {{ "question": "Match items", "type": "MATCHTHEFOLLOWING", "left": ["Item 1", "Item 2"], "right": ["Match 1", "Match 2"] }}
- VERYSHORT/SHORT/ESSAY: {{ "question": "...", "type": "VERYSHORT", "answer": "..." }}

### REQUIRED SECTIONS & QUESTION COUNTS ###
{section_text}

### OUTPUT FORMAT ###
Respond with valid JSON only. No text outside JSON.

{{
  "paper_id": "{task_id}-{p+1}",
  "standard": "{std}",
  "subject": "{subject}",
  "chapters_used": {json.dumps(chapters)},
  "sections": [
    {sections_json_block}
  ]
}}"""

            response = await client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2
            )

            content = response.choices[0].message.content
            
            # Log usage
            if hasattr(response, 'usage') and response.usage:
                from app.utils.ai_usage_logger import log_ai_usage
                await log_ai_usage("ADMIN", "Question Generation", "gpt-4o-mini", response.usage)
            cleaned = content.replace("```json", "").replace("```", "").strip()

            try:
                paper_json = json.loads(cleaned)
            except Exception:
                paper_json = {"paper_id": f"{task_id}-{p+1}", "sections": []}

            if not isinstance(paper_json, dict):
                paper_json = {"paper_id": f"{task_id}-{p+1}", "sections": []}

            # Guarantee paper_id exists in paper_json
            paper_id_val = paper_json.get("paper_id") or f"{task_id}-{p+1}"
            paper_json["paper_id"] = paper_id_val

            # Post-process & validate paper structure, deduplicate, enforce options & marks
            paper_json = post_process_and_validate_paper(paper_json, total_marks, std, subject)

            # Collect all question texts from this paper to exclude from next papers
            for section in paper_json.get("sections", []):
                for q in section.get("questions", []):
                    if isinstance(q, dict):
                        q_text = q.get("question") or q.get("text") or ""
                    else:
                        q_text = str(q)
                    
                    if q_text:
                        used_questions.append(q_text.strip())

            # --- PDF Generation ---
            print(f"[BG-GEN] Step 3: Rendering PDF for Paper {p+1}...")
            paper_json["marks"] = total_marks
            paper_json["standard"] = str(std)
            paper_json["subject"] = subject
            user_time = task.get("time_limit")
            if user_time:
                paper_json["time"] = f"TIME - {user_time} MINUTES" if str(user_time).isdigit() else str(user_time)
            else:
                if total_marks >= 100:
                    paper_json["time"] = "TIME - 180 MINUTES"
                elif total_marks >= 80:
                    paper_json["time"] = "TIME - 150 MINUTES"
                elif total_marks >= 50:
                    paper_json["time"] = "TIME - 90 MINUTES"
                else:
                    paper_json["time"] = "TIME - 60 MINUTES"

            paper_filename = f"{GENERATED_PDF_DIR}/{paper_id_val}.pdf"
            try:
                if std <= 5:
                    save_primary_question_paper(paper_json, paper_filename)
                else:
                    save_scert_question_paper(paper_json, paper_filename)
            except Exception as e:
                print(f"Failed to generate PDF for paper {paper_id_val}: {e}")

            # Insert JSON into DB with pdf_path included
            result = await db.generated_papers.insert_one({
                "task_id": task_id,
                "paper_index": p + 1,
                "paper": paper_json,
                "pdf_path": paper_filename,
                "created_at": get_ist_now(),
            })
            generated_ids.append(str(result.inserted_id))

            # Update progress
            await db.question_tasks.update_one(
                {"_id": ObjectId(task_id)},
                {"$set": {"progress": int((p + 1) / papers * 100)}}
            )

    except Exception as e:
        err_str = str(e)
        print(f"CRITICAL: Question Generation Worker Failed for task {task_id}: {err_str}")

        # Classify the error into a friendly, human-readable message
        if "credit_balance_exhausted" in err_str or "insufficient_quota" in err_str:
            friendly_error = (
                "⚠️ OpenAI Credits Exhausted: Your OpenAI API account has no remaining credits. "
                "Please top up your balance at https://platform.openai.com/settings/organization/billing "
                "and then try generating again."
            )
        elif "invalid_api_key" in err_str or "Incorrect API key" in err_str:
            friendly_error = (
                "🔑 Invalid OpenAI API Key: The API key in your .env file is incorrect or has been revoked. "
                "Please set a valid OPENAI_API_KEY and restart the server."
            )
        elif "RateLimitError" in err_str or "rate_limit" in err_str:
            friendly_error = (
                "⏳ OpenAI Rate Limit Hit: Too many requests were sent in a short time. "
                "Please wait a few minutes and try generating again."
            )
        elif "Connection" in err_str or "timeout" in err_str.lower():
            friendly_error = (
                "🌐 Network Error: Could not reach the OpenAI API during question generation. "
                "Please check your internet connection and try again."
            )
        else:
            friendly_error = f"Question generation failed. Reason: {err_str}"

        await db.question_tasks.update_one(
            {"_id": ObjectId(task_id)},
            {"$set": {"status": "failed", "message": friendly_error}}
        )
        if activity_log_id:
            await db.admin_activity_logs.update_one(
                {"_id": ObjectId(activity_log_id)},
                {"$set": {"status": "failed", "details": f"Failed to generate questions for task {task_id}: {friendly_error}"}}
            )
        return

    # Mark job completed
    await db.question_tasks.update_one(
        {"_id": ObjectId(task_id)},
        {"$set": {"status": "completed", "generated": generated_ids}}
    )
    if activity_log_id:
        task = await db.question_tasks.find_one({"_id": ObjectId(task_id)})
        if task:
            await db.admin_activity_logs.update_one(
                {"_id": ObjectId(activity_log_id)},
                {"$set": {"status": "completed", "details": f"Generated {task.get('papers', 1)} question paper(s) of {task.get('marks', 0)} marks for Class {task.get('standard')} {task.get('subject')}"}}
            )

# --------------------------
# ROUTES - JOB STATUS / GENERATED PAPERS
# --------------------------

@router.get("/question-task-status/{task_id}", dependencies=[Depends(require_permission("Exams, Textbooks & Syllabus", "read"))])
async def question_task_status(task_id: str):
    task = await db.question_tasks.find_one({"_id": ObjectId(task_id)})
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "task_id": task_id,
        "status": task.get("status", "unknown"),
        "progress": task.get("progress", 0),
        "message": task.get("message", "")
    }
    

def _ensure_pdf_exists(paper_doc: dict, force_rerender: bool = False) -> Optional[str]:
    """
    Checks if PDF file exists on disk in app/static/generated_papers for a paper record;
    if missing, mislocated, or force_rerender is True, re-renders PDF on the fly from stored JSON.
    Returns static PDF URL (e.g. /generated_papers/xxx.pdf) or None.
    """
    paper_info = paper_doc.get("paper") or {}
    if not isinstance(paper_info, dict):
        return None

    paper_id_code = paper_info.get("paper_id") or str(paper_doc.get("_id", "paper"))
    paper_info["paper_id"] = paper_id_code

    filename = f"{paper_id_code}.pdf"
    canonical_pdf_path = os.path.join(GENERATED_PDF_DIR, filename)

    # 1. Check if canonical PDF exists; if missing check legacy/alternate path and copy
    if not force_rerender and not os.path.exists(canonical_pdf_path):
        old_pdf_path = paper_doc.get("pdf_path")
        if old_pdf_path and os.path.exists(old_pdf_path) and os.path.abspath(old_pdf_path) != os.path.abspath(canonical_pdf_path):
            try:
                import shutil
                shutil.copy2(old_pdf_path, canonical_pdf_path)
            except Exception as e:
                print(f"[AUTO-HEAL-PDF] Could not copy from {old_pdf_path}: {e}")

    # 2. If missing or force_rerender is True, re-render PDF on the fly from paper_info JSON
    if (force_rerender or not os.path.exists(canonical_pdf_path)) and paper_info:
        try:
            raw_std = paper_info.get("standard") or paper_doc.get("standard") or 1
            try:
                std = int(raw_std)
            except (ValueError, TypeError):
                std = 1

            paper_info["standard"] = str(std)
            if "subject" not in paper_info or not paper_info["subject"]:
                paper_info["subject"] = paper_doc.get("subject") or "General"
            if "marks" not in paper_info or not paper_info["marks"]:
                paper_info["marks"] = paper_doc.get("marks") or 50

            # Sanitize time string in paper_info
            raw_time_str = str(paper_info.get("time") or "")
            clean_time_str = re.sub(r'\s*TOTAL\s*MARKS.*', '', raw_time_str, flags=re.IGNORECASE).strip()
            if not clean_time_str or "MINUTES" not in clean_time_str.upper():
                m_val = paper_info["marks"]
                clean_time_str = "TIME - 90 MINUTES" if int(m_val) >= 50 else "TIME - 45 MINUTES"
            paper_info["time"] = clean_time_str

            if std <= 5:
                save_primary_question_paper(paper_info, canonical_pdf_path)
            else:
                save_scert_question_paper(paper_info, canonical_pdf_path)
        except Exception as e:
            print(f"[AUTO-HEAL-PDF] Failed to re-render PDF on the fly for {paper_id_code}: {e}")

    if os.path.exists(canonical_pdf_path):
        mtime = int(os.path.getmtime(canonical_pdf_path))
        return f"/generated_papers/{filename}?v={mtime}"
    return None


@router.get("/generated-papers")
async def get_generated_papers(task_id: Optional[str] = None):
    q = {}
    if task_id and task_id != "undefined":
        q["task_id"] = task_id
    docs = await db.generated_papers.find(q).sort([("created_at", -1), ("_id", -1)]).to_list(None)
    for d in docs:
        d["_id"] = str(d["_id"])
        if "created_at" in d:
            d["created_at"] = to_ist_iso(d["created_at"])
        paper_info = d.get("paper", {})
        pdf_url = _ensure_pdf_exists(d, force_rerender=False)

        d["pdf_url"] = pdf_url
        d["download_url"] = pdf_url

        std = paper_info.get("standard") or d.get("standard", "N/A")
        sub = paper_info.get("subject") or d.get("subject", "N/A")
        chaps = paper_info.get("chapters_used", []) or d.get("chapters", [])
        chap_str = chaps[0] if chaps else "N/A"
        if len(chaps) > 1:
            chap_str += f" +{len(chaps)-1} more"

        d["filename"] = f"Class {std} {sub} - {chap_str}"
    return docs


@router.delete("/generated-paper/{paper_id}", dependencies=[Depends(require_permission("Exams, Textbooks & Syllabus", "delete"))])
async def delete_generated_paper(paper_id: str):
    doc = await db.generated_papers.find_one({"_id": ObjectId(paper_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Paper not found")

    # Delete PDF file from folder
    pdf_path = doc.get("pdf_path")
    if pdf_path and os.path.exists(pdf_path):
        os.remove(pdf_path)

    await db.generated_papers.delete_one({"_id": ObjectId(paper_id)})

    return {"status": "deleted", "message": "Question paper removed successfully"}


@router.get("/generated-papers/filter", dependencies=[Depends(require_permission("Exams, Textbooks & Syllabus", "read"))])
async def get_generated_papers_filter(standard: str, subject: str):
    docs = await db.generated_papers.find(
        {"$or": [{"paper.standard": str(standard), "paper.subject": subject}, {"standard": str(standard), "subject": str(subject)}]}
    ).sort([("created_at", -1), ("_id", -1)]).to_list(None)

    for d in docs:
        d["_id"] = str(d["_id"])
        if "created_at" in d:
            d["created_at"] = to_ist_iso(d["created_at"])
        paper_info = d.get("paper", {})
        pdf_url = _ensure_pdf_exists(d, force_rerender=False)

        d["pdf_url"] = pdf_url
        d["download_url"] = pdf_url

        std = paper_info.get("standard") or d.get("standard", standard)
        sub = paper_info.get("subject") or d.get("subject", subject)
        chaps = paper_info.get("chapters_used", []) or d.get("chapters", [])
        chap_str = chaps[0] if chaps else "N/A"
        if len(chaps) > 1:
            chap_str += f" +{len(chaps)-1} more"

        d["filename"] = f"Class {std} {sub} - {chap_str}"

    return docs

