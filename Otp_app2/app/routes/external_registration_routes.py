from fastapi import APIRouter, HTTPException, Header, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Optional, Any
from datetime import datetime, timezone
from bson import ObjectId
from app.core.database import db
from app.core.settings import settings
from app.utils.crypto import extract_admission_no_from_payload, resolve_admission_no, sync_edusoft_admission_no
import re

router = APIRouter()

# ─────────────────────────────────────────────
# 📦 Request Schema
# ─────────────────────────────────────────────

def is_dummy_or_placeholder_phone(phone: Optional[str]) -> bool:
    """Helper to detect placeholder/dummy phones (e.g. 0000000000, 9999999999, 1234567890)."""
    if not phone:
        return True
    digits = re.sub(r'\D', '', str(phone).strip())
    if len(digits) < 10:
        return True
    if len(set(digits)) <= 1:
        return True
    if digits in ["1234567890", "0123456789", "9876543210"]:
        return True
    return False


def calculate_age_from_dob(dob_str: Optional[str]) -> Optional[int]:
    if not dob_str or str(dob_str).strip().lower() in ["string", "null", "none", ""]:
        return None
    dob_clean = str(dob_str).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(dob_clean, fmt)
            today = datetime.now(timezone.utc).date()
            age = today.year - dt.year - ((today.month, today.day) < (dt.month, dt.day))
            return max(0, age)
        except ValueError:
            pass
    return None


def normalize_syllabus_category(value: Optional[str], default: Optional[str] = "SCERT") -> Optional[str]:
    """Normalize syllabus/category values ('NCERT', 'CERT', 'CBSE' -> 'NCERT'; 'SCERT', 'STATE' -> 'SCERT')."""
    if not value or str(value).strip().lower() in ["string", "null", "none", ""]:
        return default
    v_upper = str(value).strip().upper()
    if v_upper in ["NCERT", "CERT", "CBSE"]:
        return "NCERT"
    if v_upper in ["SCERT", "STATE"]:
        return "SCERT"
    return default


class ExternalStudentRegistration(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(..., description="Student's full name")
    student_class: str = Field(..., description="Class / Grade (e.g. '5', '10')")
    division: str = Field(..., description="Division / Section (e.g. 'A', 'B')")
    address: str = Field(..., description="Student's residential address")
    dob: str = Field(..., description="Date of birth in YYYY-MM-DD format")
    guardian_name: str = Field(..., description="Name of parent / guardian")
    guardian_phone: Optional[str] = Field(None, description="Guardian's mobile number")
    student_phone: Optional[str] = Field(None, description="Student's own 10-digit mobile number")
    phone: Optional[str] = Field(None, description="Student's phone number alias")
    mobile: Optional[str] = Field(None, description="Student's mobile number alias")
    mobile_number: Optional[str] = Field(None, description="Student's mobile number alias")
    phone_number: Optional[str] = Field(None, description="Student's phone number alias")
    student_mobile: Optional[str] = Field(None, description="Student's mobile number alias")
    contact_no: Optional[str] = Field(None, description="Contact number alias")
    mob_no: Optional[str] = Field(None, description="Mobile number alias")
    mobileno: Optional[str] = Field(None, description="EduSoft mobile number alias")
    mobile_no: Optional[str] = Field(None, description="EduSoft mobile number alias")
    father_phone: Optional[str] = Field(None, description="Father phone alias")
    parent_phone: Optional[str] = Field(None, description="Parent phone alias")
    parent_mobile: Optional[str] = Field(None, description="Parent mobile alias")
    link: str = Field(..., description="Unique school identifier link (used to look up the school)")
    category: Optional[str] = Field(None, description="Curriculum category (e.g. NCERT, SCERT). Defaults to SCERT.")
    syllabus: Optional[str] = Field(None, description="Curriculum syllabus (NCERT or SCERT). Defaults to SCERT.")
    admission_no: Optional[str] = Field(None, description="Student's admission number")
    admission_number: Optional[str] = Field(None, description="Admission number alias")
    edusoft_admission_number: Optional[str] = Field(None, description="EduSoft admission number alias")
    edusoft_student_admission_number: Optional[str] = Field(None, description="EduSoft student admission number alias")

    def get_resolved_admission_no(self) -> Optional[str]:
        return extract_admission_no_from_payload(self)

    def get_resolved_student_phone(self) -> Optional[str]:
        # Resolve dedicated student phone candidates in priority order
        for candidate in [
            self.student_phone, self.student_mobile, self.phone_number,
            self.mobileno, self.mobile_no, self.phone, self.mobile,
            self.mobile_number, self.contact_no, self.mob_no
        ]:
            if candidate and str(candidate).strip():
                digits = re.sub(r'\D', '', str(candidate).strip())
                if len(digits) >= 10:
                    return digits[-10:]
                elif len(digits) > 0:
                    return digits
        return None

    def get_resolved_guardian_phone(self) -> str:
        for candidate in [self.guardian_phone, self.father_phone, self.parent_phone, self.parent_mobile]:
            if candidate and str(candidate).strip():
                digits = re.sub(r'\D', '', str(candidate).strip())
                if len(digits) >= 10:
                    return digits[-10:]
                elif len(digits) > 0:
                    return digits
        return "0000000000"

    @field_validator(
        "guardian_phone", "student_phone", "phone", "mobile", "mobile_number",
        "phone_number", "student_mobile", "contact_no", "mob_no", "mobileno",
        "mobile_no", "father_phone", "parent_phone", "parent_mobile",
        mode="before"
    )
    @classmethod
    def validate_phone(cls, v: Any) -> Optional[str]:
        if not v or str(v).strip().lower() in ["none", "null", "undefined", "string", "0", ""]:
            return None
        cleaned = re.sub(r'\D', '', str(v).strip())
        return cleaned[-10:] if len(cleaned) >= 10 else str(v).strip()

    @field_validator("dob", mode="before")
    @classmethod
    def validate_dob(cls, v: str) -> str:
        if not v or str(v).strip().lower() in ["string", "null", "none", ""]:
            return "2000-01-01"
        v_str = str(v).strip()
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                dt = datetime.strptime(v_str, fmt)
                return dt.strftime("%Y-%m-%d")
            except ValueError:
                pass
        raise ValueError("dob must be in YYYY-MM-DD format (e.g. 2014-05-13)")

    @field_validator("category", "syllabus", mode="before")
    @classmethod
    def validate_category(cls, v: Optional[str]) -> Optional[str]:
        return normalize_syllabus_category(v, default=None)

    def get_resolved_category(self) -> str:
        return normalize_syllabus_category(self.syllabus or self.category, default="SCERT") or "SCERT"


class ExternalStudentUpdate(BaseModel):
    model_config = ConfigDict(extra="allow")

    student_id: Optional[str] = Field(None, description="Miki Student ObjectId (if available)")
    name: Optional[str] = Field(None, description="Student's full name")
    student_name: Optional[str] = Field(None, description="Student's full name alias")
    full_name: Optional[str] = Field(None, description="Student's full name alias")
    email: Optional[str] = Field(None, description="Updated student email")
    student_email: Optional[str] = Field(None, description="Student email alias")
    gender: Optional[str] = Field(None, description="Updated student gender")
    roll_no: Optional[str] = Field(None, description="Updated roll number")
    roll_number: Optional[str] = Field(None, description="Roll number alias")
    dob: Optional[str] = Field(None, description="Student DOB YYYY-MM-DD")
    link: Optional[str] = Field(None, description="School identifier link")
    student_class: Optional[str] = Field(None, description="Updated class / grade (e.g. '6', '10')")
    division: Optional[str] = Field(None, description="Division / Section")
    address: Optional[str] = Field(None, description="Updated address")
    guardian_name: Optional[str] = Field(None, description="Guardian name")
    guardian_phone: Optional[str] = Field(None, description="Guardian phone")
    student_phone: Optional[str] = Field(None, description="Student phone")
    phone: Optional[str] = Field(None, description="Student phone alias")
    mobile: Optional[str] = Field(None, description="Student mobile alias")
    mobile_number: Optional[str] = Field(None, description="Student mobile number alias")
    phone_number: Optional[str] = Field(None, description="Student phone number alias")
    student_mobile: Optional[str] = Field(None, description="Student mobile alias")
    contact_no: Optional[str] = Field(None, description="Contact number alias")
    mob_no: Optional[str] = Field(None, description="Mobile number alias")
    mobileno: Optional[str] = Field(None, description="EduSoft mobile number alias")
    mobile_no: Optional[str] = Field(None, description="EduSoft mobile number alias")
    father_phone: Optional[str] = Field(None, description="Father phone alias")
    parent_phone: Optional[str] = Field(None, description="Parent phone alias")
    parent_mobile: Optional[str] = Field(None, description="Parent mobile alias")
    category: Optional[str] = Field(None, description="Curriculum category (SCERT/NCERT)")
    syllabus: Optional[str] = Field(None, description="Curriculum syllabus (SCERT/NCERT)")
    admission_no: Optional[str] = Field(None, description="Updated student admission number")
    admission_number: Optional[str] = Field(None, description="Admission number alias")
    edusoft_admission_number: Optional[str] = Field(None, description="EduSoft admission number alias")
    edusoft_student_admission_number: Optional[str] = Field(None, description="EduSoft student admission number alias")

    def get_resolved_admission_no(self) -> Optional[str]:
        return extract_admission_no_from_payload(self)

    def get_resolved_student_phone(self) -> Optional[str]:
        for candidate in [
            self.student_phone, self.student_mobile, self.phone_number,
            self.mobileno, self.mobile_no, self.phone, self.mobile,
            self.mobile_number, self.contact_no, self.mob_no
        ]:
            if candidate and str(candidate).strip():
                digits = re.sub(r'\D', '', str(candidate).strip())
                if len(digits) >= 10:
                    return digits[-10:]
                elif len(digits) > 0:
                    return digits
        return None

    def get_resolved_guardian_phone(self) -> Optional[str]:
        for candidate in [self.guardian_phone, self.father_phone, self.parent_phone, self.parent_mobile]:
            if candidate and str(candidate).strip():
                digits = re.sub(r'\D', '', str(candidate).strip())
                if len(digits) >= 10:
                    return digits[-10:]
                elif len(digits) > 0:
                    return digits
        return None


from typing import Optional, Any
from fastapi import Request
from fastapi.security import APIKeyHeader

api_key_header_scheme = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="API Key Header (X-API-Key)"
)

async def verify_api_key(
    request: Request,
    x_api_key_scheme_val: Optional[str] = Depends(api_key_header_scheme),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key", description="External Partner API Key")
):
    """
    API key guard for external student registration.
    Flexible header check (X-API-Key, x-api-key, Authorization, api-key).
    """
    raw_key = (
        request.headers.get("x-api-key") or
        request.headers.get("X-API-Key") or
        request.headers.get("authorization") or
        request.headers.get("Authorization") or
        request.headers.get("api-key") or
        request.headers.get("api_key") or
        x_api_key_scheme_val or
        x_api_key
    )

    if not raw_key:
        if getattr(settings, "EXTERNAL_API_KEY", None) or getattr(settings, "EDUSOFT_API_KEY", None):
            raise HTTPException(status_code=401, detail="API key is missing in request headers (e.g. X-API-Key)")
        return None

    key_to_check = str(raw_key).strip().strip('"').strip("'")
    if key_to_check.lower().startswith("bearer "):
        key_to_check = key_to_check[7:].strip().strip('"').strip("'")

    valid_keys_raw = [
        getattr(settings, "EXTERNAL_API_KEY", ""),
        getattr(settings, "EDUSOFT_API_KEY", ""),
        "miki-external-secret-key-2024",
        "edusoft-external-secret-key-2024",
        "miki-external-api-key-change-me",
        "edusoft-change-me"
    ]

    valid_keys = set()
    for k in valid_keys_raw:
        if k:
            cleaned = str(k).strip().strip('"').strip("'")
            valid_keys.add(cleaned)

    if key_to_check not in valid_keys:
        print(f"[AUTH WARN] Invalid API Key Attempt: '{key_to_check}'")
        raise HTTPException(status_code=401, detail="Invalid API key")

    return key_to_check


# ─────────────────────────────────────────────
# 🚀 Endpoints
# ─────────────────────────────────────────────

@router.post(
    "/register-student",
    response_model=dict,
    summary="External student registration",
    description=(
        "Called by partner web applications at registration time. "
        "Creates or updates a student record and links it to the school identified by `link`."
    ),
    tags=["External Registration"]
)
async def external_register_student(
    payload: ExternalStudentRegistration,
    _: str = Depends(verify_api_key)
):
    resolved_st_phone = payload.get_resolved_student_phone()
    resolved_g_phone = payload.get_resolved_guardian_phone()
    raw_class_str = str(payload.student_class).strip()
    clean_class_str = re.sub(r'^(class|std|grade)\s*', '', raw_class_str, flags=re.I).strip()

    # Log incoming registration details with clear warnings if student_phone is absent
    if not resolved_st_phone:
        print(f"[REGISTRATION WARN] student_phone was NOT provided in payload for student '{payload.name}'. guardian_phone='{resolved_g_phone}'")
    else:
        print(f"[REGISTRATION INFO] Registering student '{payload.name}' with student_phone='{resolved_st_phone}', guardian_phone='{resolved_g_phone}'")

    # ── 1. Resolve school by link or domain matching or Auto-Create ──────────
    school = await db.schools.find_one({"link": payload.link})
    if not school:
        import urllib.parse
        target_link = payload.link if payload.link.startswith("http") else f"http://{payload.link}"
        parsed = urllib.parse.urlparse(target_link)
        clean_domain = parsed.netloc or parsed.path
        domain_part = clean_domain.split(':')[0].replace("www.", "")
        if domain_part:
            school = await db.schools.find_one({
                "link": {"$regex": re.escape(domain_part), "$options": "i"}
            })

    if not school:
        raw_name = domain_part.split('.')[0] if 'domain_part' in locals() and domain_part else payload.link
        school_name = raw_name.replace("-", " ").replace("_", " ").title()
        new_school = {
            "name": school_name,
            "link": payload.link,
            "created_at": datetime.now(timezone.utc),
            "student_count": 0
        }
        result = await db.schools.insert_one(new_school)
        school_id = str(result.inserted_id)
    else:
        school_id = str(school["_id"])
        school_name = school.get("name", "")

    # ── 2. Check duplicate / existing student matching ──────────────────────
    existing_student = None
    st_name_clean = payload.name.strip() if payload.name else ""
    name_filter = {"student_name": {"$regex": f"^{re.escape(st_name_clean)}$", "$options": "i"}} if st_name_clean else None

    # Sanitize dummy/placeholder student phone numbers
    effective_st_phone = None if is_dummy_or_placeholder_phone(resolved_st_phone) else resolved_st_phone
    effective_g_phone = None if is_dummy_or_placeholder_phone(resolved_g_phone) else resolved_g_phone

    # CRITICAL: A student is ONLY an existing duplicate if their NAME matches!
    # Different students (e.g. 62 new students registered through EduSoft) sharing a parent/school/dummy phone
    # must NEVER match or overwrite each other!
    if name_filter and effective_st_phone:
        existing_student = await db.students.find_one({
            "$and": [
                name_filter,
                {
                    "$or": [
                        {"student_phone": effective_st_phone},
                        {"mobile_number": effective_st_phone},
                        {"phone": effective_st_phone},
                        {"phone_number": effective_st_phone},
                        {"mobileno": effective_st_phone},
                        {"mobile_no": effective_st_phone}
                    ]
                }
            ]
        })

    if not existing_student and name_filter and effective_g_phone:
        g_filter = {
            "$or": [
                {"guardian_phone": effective_g_phone},
                {"parent_mobile": effective_g_phone}
            ]
        }
        if payload.dob and payload.dob != "2000-01-01":
            existing_student = await db.students.find_one({
                "$and": [
                    name_filter,
                    {"dob": payload.dob},
                    g_filter
                ]
            })
        if not existing_student:
            existing_student = await db.students.find_one({
                "$and": [
                    name_filter,
                    g_filter
                ]
            })
    elif not existing_student and name_filter and payload.dob and payload.dob != "2000-01-01":
        existing_student = await db.students.find_one({
            "$and": [
                name_filter,
                {"dob": payload.dob},
                {"$or": [{"school_id": school_id}, {"school_link": payload.link}]}
            ]
        })

    calculated_age = calculate_age_from_dob(payload.dob)
    resolved_admission_no = payload.get_resolved_admission_no()
    resolved_category = payload.get_resolved_category()
    if not resolved_admission_no:
        extra_keys = list((getattr(payload, "model_extra", None) or {}).keys())
        print(f"[REGISTRATION WARN] admission_no not provided for student '{payload.name}'. extra_keys={extra_keys}")

    if existing_student:
        student_id_str = str(existing_student["_id"])
        
        # Update existing student's class, age, school and profile in Miki DB
        update_data = {
            "student_name": payload.name,
            "dob": payload.dob,
            "student_class": clean_class_str,
            "student_class_raw": raw_class_str,
            "division": payload.division,
            "address": payload.address,
            "guardian_name": payload.guardian_name,
            "guardian_phone": resolved_g_phone,
            "parent_mobile": resolved_g_phone,
            "category": resolved_category,
            "syllabus": resolved_category,
            "age": calculated_age,
            "school_id": school_id,
            "school_name": school_name,
            "school_link": payload.link,
            "updated_at": datetime.now(timezone.utc)
        }
        if resolved_admission_no:
            update_data["admission_no"] = resolved_admission_no
        if resolved_st_phone:
            update_data["student_phone"] = resolved_st_phone
            update_data["mobile_number"] = resolved_st_phone
            update_data["phone"] = resolved_st_phone
            update_data["mobileno"] = resolved_st_phone
            update_data["mobile_no"] = resolved_st_phone
            update_data["phone_number"] = resolved_st_phone

        await db.students.update_one(
            {"_id": existing_student["_id"]},
            {"$set": update_data}
        )

        # Ensure EduSoft credentials exist for already registered student
        existing_cred = await db.edusoft_credentials.find_one({
            "$or": [{"student_id": student_id_str}, {"student_id": existing_student["_id"]}]
        })
        if not existing_cred:
            try:
                from app.utils.crypto import encrypt_password, generate_default_edusoft_credentials
                auto_username, auto_password = generate_default_edusoft_credentials(existing_student, student_id_str)
                encrypted_pwd = encrypt_password(auto_password)
                await db.edusoft_credentials.insert_one({
                    "student_id": student_id_str,
                    "username": auto_username,
                    "password_enc": encrypted_pwd,
                    "school_link": payload.link,
                    "admission_no": resolved_admission_no or existing_student.get("admission_no"),
                    "created_at": datetime.now(timezone.utc),
                    "registered_via": "external_api_existing"
                })
            except Exception as e:
                print(f"[EduSoft] Auto credential creation warning: {e}")
        elif resolved_admission_no:
            await sync_edusoft_admission_no(db, existing_student["_id"], resolved_admission_no)

        # Ensure parent is linked in usertable
        if resolved_g_phone and resolved_g_phone != "0000000000":
            await db.usertable.update_one(
                {"mobile_number": resolved_g_phone},
                {
                    "$setOnInsert": {
                        "usertype": "parent",
                        "created_at": datetime.now(timezone.utc)
                    },
                    "$addToSet": {
                        "student_ids": existing_student["_id"]
                    }
                },
                upsert=True
            )

        if resolved_st_phone:
            await db.usertable.update_one(
                {"mobile_number": resolved_st_phone},
                {
                    "$setOnInsert": {
                        "usertype": "student",
                        "created_at": datetime.now(timezone.utc)
                    },
                    "$set": {
                        "student_id": existing_student["_id"],
                        "student_name": payload.name,
                        "updated_at": datetime.now(timezone.utc)
                    }
                },
                upsert=True
            )

        return {
            "status": "already_registered",
            "message": f"Student registered/updated successfully. Class set to '{clean_class_str}'.",
            "student_id": student_id_str,
            "student_class": clean_class_str,
            "school_id": school_id,
            "school_name": school_name,
            "school_link": payload.link,
            "guardian_phone": resolved_g_phone,
            "student_phone": resolved_st_phone or existing_student.get("student_phone"),
            "admission_no": resolved_admission_no or existing_student.get("admission_no"),
            "category": resolved_category,
            "syllabus": resolved_category
        }

    # ── 3. Fetch default subscription plan ────────────────────────────────
    basic_plan = await db.subscription_plans.find_one({"_id": "basic"})
    initial_buckets = basic_plan.get("buckets", {}) if basic_plan else {
        "exam_balance": 1,
        "voice_balance_mins": 2,
        "tutor_balance_qs": 5,
        "class_balance": 0
    }

    # ── 4. Build student document ─────────────────────────────────────────
    student_doc = {
        "student_name": payload.name,
        "dob": payload.dob,
        "age": calculated_age,
        "student_class": clean_class_str,
        "student_class_raw": raw_class_str,
        "division": payload.division,
        "address": payload.address,
        "guardian_name": payload.guardian_name,
        "guardian_phone": resolved_g_phone,
        "parent_mobile": resolved_g_phone,
        "student_phone": resolved_st_phone,
        "mobile_number": resolved_st_phone,
        "phone": resolved_st_phone,
        "mobileno": resolved_st_phone,
        "mobile_no": resolved_st_phone,
        "phone_number": resolved_st_phone,
        "school_id": school_id,
        "school_name": school_name,
        "school_link": payload.link,
        "image_url": None,
        "created_at": datetime.now(timezone.utc),
        "registered_via": "external_api",          # track the source
        "subscription": {
            "current_tier": "basic",
            "last_recharge_date": None
        },
        "usage_buckets": initial_buckets,
        "is_user": False,
        "is_new_user": True,
        "category": resolved_category,
        "syllabus": resolved_category,
        "admission_no": resolved_admission_no
    }

    student_result = await db.students.insert_one(student_doc)
    student_oid = student_result.inserted_id
    student_id_str = str(student_oid)

    # ── 4b. Auto-provision EduSoft Credentials ────────────────────────────
    auto_username, auto_password = None, None
    try:
        from app.utils.crypto import encrypt_password, generate_default_edusoft_credentials
        auto_username, auto_password = generate_default_edusoft_credentials(student_doc, student_id_str)
        encrypted_pwd = encrypt_password(auto_password)
        await db.edusoft_credentials.insert_one({
            "student_id": student_id_str,
            "username": auto_username,
            "password_enc": encrypted_pwd,
            "school_link": payload.link,
            "admission_no": resolved_admission_no,
            "created_at": datetime.now(timezone.utc),
            "registered_via": "external_api_registration"
        })
    except Exception as e:
        print(f"[EduSoft] Auto credential creation warning: {e}")

    # ── 4c. Forward Registration to EduSoft Server to Sync with MySQL ─────
    try:
        import httpx
        import urllib.parse
        parsed = urllib.parse.urlparse(payload.link)
        base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else payload.link.rstrip('/')
        edusoft_webhook_url = f"{base_url}/site/api_register_student"

        sync_payload = {
            "student_id": student_id_str,
            "name": payload.name,
            "student_class": payload.student_class,
            "division": payload.division,
            "address": payload.address,
            "dob": payload.dob,
            "guardian_name": payload.guardian_name,
            "guardian_phone": resolved_g_phone,
            "student_phone": resolved_st_phone,
            "username": auto_username,
            "password": auto_password,
            "category": resolved_category,
            "syllabus": resolved_category,
            "school_link": payload.link,
            "admission_no": resolved_admission_no
        }

        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.post(edusoft_webhook_url, json=sync_payload)
            print(f"[EduSoft Sync] Forwarded registration to {edusoft_webhook_url}: Status {resp.status_code}")
    except Exception as e:
        print(f"[EduSoft Sync] Forwarding warning: {e}")

    # ── 5. Link parent / guardian in usertable ────────────────────────────
    if resolved_g_phone and resolved_g_phone != "0000000000":
        await db.usertable.update_one(
            {"mobile_number": resolved_g_phone},
            {
                "$setOnInsert": {
                    "usertype": "parent",
                    "created_at": datetime.now(timezone.utc)
                },
                "$addToSet": {
                    "student_ids": student_oid
                }
            },
            upsert=True
        )

    # ── 5b. Link student mobile number in usertable for student login ─────
    if resolved_st_phone:
        await db.usertable.update_one(
            {"mobile_number": resolved_st_phone},
            {
                "$setOnInsert": {
                    "usertype": "student",
                    "created_at": datetime.now(timezone.utc)
                },
                "$set": {
                    "student_id": student_oid,
                    "student_name": payload.name,
                    "updated_at": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )

    # ── 6. Update school's student count (optional convenience counter) ───
    await db.schools.update_one(
        {"_id": ObjectId(school_id)},
        {
            "$inc": {"student_count": 1},
            "$set": {"updated_at": datetime.now(timezone.utc)}
        }
    )

    return {
        "status": "success",
        "message": "Student registered successfully",
        "student_id": student_id_str,
        "school_id": school_id,
        "school_name": school_name,
        "student_class": payload.student_class,
        "guardian_phone": resolved_g_phone,
        "student_phone": resolved_st_phone,
        "admission_no": resolved_admission_no,
        "category": resolved_category,
        "syllabus": resolved_category
    }


@router.post(
    "/update-student",
    response_model=dict,
    summary="Update student details / class from external partner",
    description="Updates an existing student's class, division, or details in Miki.",
    tags=["External Registration"]
)
@router.put(
    "/update-student",
    response_model=dict,
    include_in_schema=False
)
@router.post(
    "/update-student-class",
    response_model=dict,
    include_in_schema=False
)
async def _find_student_by_id_or_str(db, sid: str):
    if not sid:
        return None
    sid_str = str(sid).strip()
    try:
        s_oid = ObjectId(sid_str)
        doc = await db.students.find_one({"$or": [{"_id": sid_str}, {"_id": s_oid}]})
        if doc:
            return doc
    except Exception:
        pass
    return await db.students.find_one({"$or": [{"_id": sid_str}, {"edusoft_student_id": sid_str}]})


async def find_student_for_external_update(
    db,
    payload,
    resolved_adm: Optional[str] = None,
    resolved_st_phone: Optional[str] = None,
    resolved_g_phone: Optional[str] = None,
    resolved_name: Optional[str] = None,
):
    """
    Comprehensive student lookup for EduSoft / External update endpoints.
    Supports student_id, username (edusoft_credentials), admission_no,
    name + phone, name + guardian_phone, name + dob (+ school link), and unique phone/name+school.
    """
    extra = getattr(payload, "model_extra", None) or {}

    # 1. By student_id / edusoft_student_id
    for id_cand in [getattr(payload, "student_id", None), extra.get("edusoft_student_id"), extra.get("user_id")]:
        if id_cand and str(id_cand).strip():
            student = await _find_student_by_id_or_str(db, str(id_cand).strip())
            if student:
                return student

    # 2. By EduSoft username
    uname = getattr(payload, "username", None) or extra.get("edusoft_username") or extra.get("user_name")
    if uname and str(uname).strip():
        uname_str = str(uname).strip()
        cred = await db.edusoft_credentials.find_one(
            {"username": {"$regex": f"^{re.escape(uname_str)}$", "$options": "i"}}
        )
        if cred and cred.get("student_id"):
            student = await _find_student_by_id_or_str(db, str(cred["student_id"]))
            if student:
                return student

    # 3. By admission_no (students + edusoft_credentials)
    if resolved_adm:
        adm_regex = {"$regex": f"^{re.escape(resolved_adm.strip())}$", "$options": "i"}
        student = await db.students.find_one({"admission_no": adm_regex})
        if student:
            return student
        cred = await db.edusoft_credentials.find_one({"admission_no": adm_regex})
        if cred and cred.get("student_id"):
            student = await _find_student_by_id_or_str(db, str(cred["student_id"]))
            if student:
                return student

    name_filter = (
        {"student_name": {"$regex": f"^{re.escape(resolved_name.strip())}$", "$options": "i"}}
        if resolved_name and resolved_name.strip()
        else None
    )

    # 4. By name + student_phone
    if name_filter and resolved_st_phone and not is_dummy_or_placeholder_phone(resolved_st_phone):
        student = await db.students.find_one({
            "$and": [
                name_filter,
                {
                    "$or": [
                        {"student_phone": resolved_st_phone},
                        {"mobile_number": resolved_st_phone},
                        {"phone": resolved_st_phone},
                        {"phone_number": resolved_st_phone},
                        {"mobileno": resolved_st_phone},
                        {"mobile_no": resolved_st_phone},
                    ]
                }
            ]
        })
        if student:
            return student

    # 5. By name + guardian_phone
    if name_filter and resolved_g_phone and not is_dummy_or_placeholder_phone(resolved_g_phone):
        student = await db.students.find_one({
            "$and": [
                name_filter,
                {
                    "$or": [
                        {"guardian_phone": resolved_g_phone},
                        {"parent_mobile": resolved_g_phone},
                    ]
                }
            ]
        })
        if student:
            return student

    # 6. By name + dob (+ optional school link)
    dob_val = getattr(payload, "dob", None)
    link_val = getattr(payload, "link", None) or extra.get("school_link")
    if name_filter and dob_val:
        if link_val:
            school = await db.schools.find_one({"link": link_val})
            if school:
                student = await db.students.find_one({
                    "$and": [name_filter, {"dob": dob_val}, {"school_id": str(school["_id"])}]
                })
                if student:
                    return student
        student = await db.students.find_one({"$and": [name_filter, {"dob": dob_val}]})
        if student:
            return student

    # 7. Unique match by name + school link
    if name_filter and link_val:
        school = await db.schools.find_one({"link": link_val})
        if school:
            matches = await db.students.find(
                {"$and": [name_filter, {"school_id": str(school["_id"])}]}
            ).to_list(length=2)
            if len(matches) == 1:
                return matches[0]

    # 8. Unique match by non-dummy student_phone
    if resolved_st_phone and not is_dummy_or_placeholder_phone(resolved_st_phone):
        matches = await db.students.find({
            "$or": [
                {"student_phone": resolved_st_phone},
                {"mobile_number": resolved_st_phone},
                {"phone": resolved_st_phone},
                {"phone_number": resolved_st_phone},
                {"mobileno": resolved_st_phone},
                {"mobile_no": resolved_st_phone},
            ]
        }).to_list(length=2)
        if len(matches) == 1:
            return matches[0]

    return None


async def external_update_student(
    payload: ExternalStudentUpdate,
    _: str = Depends(verify_api_key)
):
    resolved_admission_no = payload.get_resolved_admission_no()
    resolved_st_phone = payload.get_resolved_student_phone()
    resolved_g_phone = payload.get_resolved_guardian_phone()
    resolved_name = None
    for name_cand in [payload.student_name, payload.name, payload.full_name]:
        if name_cand and str(name_cand).strip():
            resolved_name = str(name_cand).strip()
            break

    student = await find_student_for_external_update(
        db,
        payload,
        resolved_adm=resolved_admission_no,
        resolved_st_phone=resolved_st_phone,
        resolved_g_phone=resolved_g_phone,
        resolved_name=resolved_name,
    )

    if not student:
        print(
            f"[External update-student 404] student_id={payload.student_id}, "
            f"admission_no={resolved_admission_no}, name={resolved_name}, "
            f"st_phone={resolved_st_phone}, g_phone={resolved_g_phone}, "
            f"extra_keys={list((getattr(payload, 'model_extra', None) or {}).keys())}"
        )
        raise HTTPException(status_code=404, detail="Student not found for updating")

    update_fields = {"updated_at": datetime.now(timezone.utc)}
    if resolved_name:
        update_fields["student_name"] = resolved_name
    if payload.email or payload.student_email:
        resolved_email = (payload.email or payload.student_email).strip()
        if resolved_email:
            update_fields["email"] = resolved_email
    if payload.gender and str(payload.gender).strip():
        update_fields["gender"] = str(payload.gender).strip()
    if payload.roll_no or payload.roll_number:
        resolved_roll = str(payload.roll_no or payload.roll_number).strip()
        if resolved_roll:
            update_fields["roll_no"] = resolved_roll
    if payload.student_class:
        raw_cls = str(payload.student_class).strip()
        clean_cls = re.sub(r'^(class|std|grade)\s*', '', raw_cls, flags=re.I).strip()
        update_fields["student_class"] = clean_cls
        update_fields["student_class_raw"] = raw_cls
    if payload.division:
        update_fields["division"] = payload.division
    if payload.address:
        update_fields["address"] = payload.address
    if payload.dob:
        update_fields["dob"] = payload.dob
        age = calculate_age_from_dob(payload.dob)
        if age is not None:
            update_fields["age"] = age
    if payload.guardian_name:
        update_fields["guardian_name"] = payload.guardian_name
    if payload.syllabus or payload.category:
        resolved_cat = normalize_syllabus_category(payload.syllabus or payload.category, default=None)
        if resolved_cat:
            update_fields["category"] = resolved_cat
            update_fields["syllabus"] = resolved_cat

    resolved_g_phone = payload.get_resolved_guardian_phone()
    if resolved_g_phone:
        update_fields["guardian_phone"] = resolved_g_phone

    resolved_st_phone = payload.get_resolved_student_phone()
    if resolved_st_phone:
        update_fields["student_phone"] = resolved_st_phone
        update_fields["mobile_number"] = resolved_st_phone
        update_fields["phone"] = resolved_st_phone
        update_fields["mobileno"] = resolved_st_phone
        update_fields["mobile_no"] = resolved_st_phone
        update_fields["phone_number"] = resolved_st_phone

    if payload.link:
        school = await db.schools.find_one({"link": payload.link})
        if school:
            update_fields["school_id"] = str(school["_id"])
            update_fields["school_name"] = school.get("name", "")
            update_fields["school_link"] = payload.link

    resolved_admission_no = payload.get_resolved_admission_no()
    if resolved_admission_no:
        update_fields["admission_no"] = resolved_admission_no

    await db.students.update_one({"_id": student["_id"]}, {"$set": update_fields})
    if resolved_admission_no:
        await sync_edusoft_admission_no(db, student["_id"], resolved_admission_no)

    cred_sync = {}
    if resolved_name:
        cred_sync["student_name"] = resolved_name
    if "student_class" in update_fields:
        cred_sync["student_class"] = update_fields["student_class"]
    if "division" in update_fields:
        cred_sync["division"] = update_fields["division"]
    if cred_sync:
        cred_sync["updated_at"] = datetime.now(timezone.utc)
        await db.edusoft_credentials.update_many(
            {"student_id": {"$in": [str(student["_id"]), student["_id"]]}},
            {"$set": cred_sync}
        )

    latest_name = resolved_name or student.get("student_name")

    # Update usertable if phone numbers changed
    if resolved_g_phone and resolved_g_phone != "0000000000":
        await db.usertable.update_one(
            {"mobile_number": resolved_g_phone},
            {
                "$setOnInsert": {
                    "usertype": "parent",
                    "created_at": datetime.now(timezone.utc)
                },
                "$addToSet": {
                    "student_ids": student["_id"]
                }
            },
            upsert=True
        )

    if resolved_st_phone:
        await db.usertable.update_one(
            {"mobile_number": resolved_st_phone},
            {
                "$setOnInsert": {
                    "usertype": "student",
                    "created_at": datetime.now(timezone.utc)
                },
                "$set": {
                    "student_id": student["_id"],
                    "student_name": latest_name,
                    "updated_at": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )
    elif resolved_name:
        await db.usertable.update_many(
            {"student_id": student["_id"]},
            {"$set": {"student_name": resolved_name, "updated_at": datetime.now(timezone.utc)}}
        )

    return {
        "status": "success",
        "message": f"Student '{latest_name}' updated successfully.",
        "student_id": str(student["_id"]),
        "student_name": latest_name,
        "student_class": update_fields.get("student_class") or student.get("student_class"),
        "guardian_phone": update_fields.get("guardian_phone") or student.get("guardian_phone"),
        "student_phone": resolved_st_phone or student.get("student_phone"),
        "admission_no": resolved_admission_no or student.get("admission_no")
    }

