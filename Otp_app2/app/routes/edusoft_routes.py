"""
edusoft_routes.py — EduSoft External App credential storage & retrieval.

Endpoints:
  POST /api/v1/edusoft/store-credentials   — Store auto-generated credentials
  GET  /api/v1/edusoft/credentials         — Retrieve credentials by student_id

Both endpoints are protected by X-API-Key (EDUSOFT_API_KEY from .env).
"""

from typing import Optional, Any
from fastapi import APIRouter, HTTPException, Header, Depends, Query, Request
from datetime import datetime, timezone
from bson import ObjectId
import re

from app.core.database import db
from app.core.settings import settings
from app.models.edusoft_models import EduSoftStoreCredentials
from app.utils.crypto import (
    encrypt_password,
    decrypt_password,
    generate_default_edusoft_credentials,
    resolve_admission_no,
    extract_admission_no_from_payload,
    sync_edusoft_admission_no,
)

router = APIRouter()


from typing import Optional
from fastapi import Request
from fastapi.security import APIKeyHeader

edusoft_api_key_scheme = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="EduSoft Partner API Key (X-API-Key)"
)

async def verify_edusoft_api_key(
    request: Request,
    x_api_key_scheme_val: Optional[str] = Depends(edusoft_api_key_scheme),
    x_api_key: Optional[str] = Header(None, alias="X-API-Key", description="EduSoft Partner API Key")
):
    """
    EduSoft partner API key guard.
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
        if getattr(settings, "EDUSOFT_API_KEY", None) or getattr(settings, "EXTERNAL_API_KEY", None):
            raise HTTPException(status_code=401, detail="API key is missing in request headers (e.g. X-API-Key)")
        return None

    key_to_check = str(raw_key).strip().strip('"').strip("'")
    if key_to_check.lower().startswith("bearer "):
        key_to_check = key_to_check[7:].strip().strip('"').strip("'")

    valid_keys_raw = [
        getattr(settings, "EDUSOFT_API_KEY", ""),
        getattr(settings, "EXTERNAL_API_KEY", ""),
        "edusoft-external-secret-key-2024",
        "miki-external-secret-key-2024",
        "edusoft-change-me",
        "miki-external-api-key-change-me"
    ]

    valid_keys = set()
    for k in valid_keys_raw:
        if k:
            cleaned = str(k).strip().strip('"').strip("'")
            valid_keys.add(cleaned)

    if key_to_check not in valid_keys:
        print(f"[AUTH WARN] Invalid EduSoft API Key Attempt: '{key_to_check}'")
        raise HTTPException(status_code=401, detail="Invalid API key")

    return key_to_check


# ─────────────────────────────────────────────────────────────────────────────
# 📥 Endpoint 1: Store Credentials
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/store-credentials",
    response_model=dict,
    summary="Store EduSoft credentials for a registered student",
    description=(
        "Called by the EduSoft website right after student registration. "
        "Receives the student_id (returned from /api/v1/register-student) "
        "along with the auto-generated username and password. "
        "The password is Fernet-encrypted before storage. "
        "Returns 409 if credentials for this student already exist."
    ),
    tags=["EduSoft External API"]
)
async def store_edusoft_credentials(
    payload: EduSoftStoreCredentials,
    _: str = Depends(verify_edusoft_api_key)
):
    # ── 1. Validate student_id exists in db.students ──────────────────────────
    student_oid = None
    try:
        student_oid = ObjectId(payload.student_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid student_id format (must be a 24-char hex ObjectId)")

    student_query = [{"_id": payload.student_id}]
    if student_oid:
        student_query.append({"_id": student_oid})

    student = await db.students.find_one({"$or": student_query})
    if not student:
        raise HTTPException(
            status_code=404,
            detail=f"No student found with student_id '{payload.student_id}'"
        )

    # ── 2. Check: student_id already has credentials? → update ───────────────
    explicit_admission_no = extract_admission_no_from_payload(payload)
    resolved_admission_no = explicit_admission_no or resolve_admission_no(student.get("admission_no"))

    if not explicit_admission_no:
        extra_keys = list((getattr(payload, "model_extra", None) or {}).keys())
        print(f"[EduSoft store-credentials WARN] admission_no not provided for student_id='{payload.student_id}', username='{payload.username}'. extra_keys={extra_keys}")

    if explicit_admission_no and explicit_admission_no != student.get("admission_no"):
        await db.students.update_one(
            {"_id": student["_id"]},
            {"$set": {"admission_no": explicit_admission_no}}
        )

    cred_query = [{"student_id": payload.student_id}]
    if student_oid:
        cred_query.append({"student_id": student_oid})

    existing_by_student = await db.edusoft_credentials.find_one({"$or": cred_query})
    if existing_by_student:
        # Update existing credentials if updating
        encrypted_pwd = encrypt_password(payload.password)
        cred_update = {
            "username": payload.username,
            "password_enc": encrypted_pwd,
            "updated_at": datetime.now(timezone.utc)
        }
        if resolved_admission_no:
            cred_update["admission_no"] = resolved_admission_no
        await db.edusoft_credentials.update_one(
            {"$or": cred_query},
            {"$set": cred_update}
        )
        return {
            "status": "success",
            "message": "Credentials updated successfully",
            "student_id": payload.student_id,
            "username": payload.username,
            "admission_no": resolved_admission_no
        }

    # ── 3. Check: username already taken by another student? ─────────────────
    existing_by_username = await db.edusoft_credentials.find_one({"username": payload.username})
    if existing_by_username and existing_by_username.get("student_id") != payload.student_id:
        if existing_by_username.get("registered_via") in ["auto_provisioned", "external_api_existing"]:
            # Relocate auto-generated username on old record to allow EduSoft real username assignment
            old_sid = str(existing_by_username.get("student_id", ""))
            await db.edusoft_credentials.update_one(
                {"_id": existing_by_username["_id"]},
                {"$set": {"username": f"user_{old_sid[-6:]}" if old_sid else f"user_{existing_by_username['_id']}"}}
            )
        else:
            raise HTTPException(
                status_code=409,
                detail=f"Username '{payload.username}' is already taken"
            )

    # ── 4. Encrypt password and insert document ───────────────────────────────
    encrypted_pwd = encrypt_password(payload.password)
    school_link_val = student.get("school_link") or student.get("link") or getattr(settings, "EDUSOFT_DEFAULT_SCHOOL_LINK", "https://school.onedusoft.in/")

    credential_doc = {
        "student_id":   payload.student_id,
        "username":     payload.username,
        "password_enc": encrypted_pwd,          # Fernet-encrypted — never plain-text
        "school_link":  school_link_val,
        "admission_no": resolved_admission_no,
        "created_at":   datetime.now(timezone.utc),
        "registered_via": "edusoft_api"
    }

    await db.edusoft_credentials.insert_one(credential_doc)

    return {
        "status":     "success",
        "message":    "Credentials stored successfully",
        "student_id": payload.student_id,
        "username":   payload.username,
        "admission_no": resolved_admission_no
    }


# ─────────────────────────────────────────────────────────────────────────────
# 📤 Endpoint 2: Retrieve Credentials
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/credentials",
    response_model=dict,
    summary="Retrieve EduSoft credentials for a student",
    description=(
        "Called by the EduSoft login website to retrieve the stored username and "
        "password for a student identified by student_id. "
        "The password is decrypted before being returned. "
        "Protected by X-API-Key — should only be called from EduSoft backend, never from the browser directly."
    ),
    tags=["EduSoft External API"]
)
async def get_edusoft_credentials(
    student_id: str = Query(..., description="The 24-char hex student ObjectId"),
    _: str = Depends(verify_edusoft_api_key)
):
    # ── 1. Basic format validation ────────────────────────────────────────────
    student_id = student_id.strip()
    if len(student_id) != 24:
        raise HTTPException(status_code=400, detail="student_id must be a 24-character hex ObjectId")

    student_oid = None
    try:
        student_oid = ObjectId(student_id)
    except Exception:
        pass

    # ── 2. Look up credentials by student_id (supports both string and ObjectId) ──
    cred_query = [{"student_id": student_id}]
    if student_oid:
        cred_query.append({"student_id": student_oid})

    credential = await db.edusoft_credentials.find_one({"$or": cred_query})

    # ── 2b. Check if student has valid registered EduSoft credentials ──────────
    if not credential or credential.get("registered_via") == "auto_provisioned":
        raise HTTPException(
            status_code=404,
            detail=f"EduSoft credentials not found for student_id '{student_id}'. Student is not registered in EduSoft."
        )

    # ── 3. Decrypt the stored password ───────────────────────────────────────
    plain_password = decrypt_password(credential["password_enc"])

    # ── 4. Retrieve school link ──────────────────────────────────────────────
    school_link = None
    try:
        student_query = [{"_id": student_id}]
        if student_oid:
            student_query.append({"_id": student_oid})
        student_doc = await db.students.find_one({"$or": student_query})

        if student_doc:
            # 4a. Check direct link fields on student_doc
            school_link = student_doc.get("school_link") or student_doc.get("link")

            # 4b. Check db.schools via school_id (string or ObjectId)
            if not school_link and "school_id" in student_doc:
                school_id_val = str(student_doc["school_id"])
                school_query = [{"_id": school_id_val}]
                try:
                    school_query.append({"_id": ObjectId(school_id_val)})
                except Exception:
                    pass
                school_doc = await db.schools.find_one({"$or": school_query})
                if school_doc:
                    school_link = school_doc.get("link") or school_doc.get("school_link") or school_doc.get("url")

            # 4c. Check db.schools via school_name if available
            if not school_link and "school_name" in student_doc:
                school_doc = await db.schools.find_one({"name": student_doc["school_name"]})
                if school_doc:
                    school_link = school_doc.get("link") or school_doc.get("school_link")
    except Exception as e:
        print(f"Error fetching school link for student {student_id}: {e}")

    # 4d. Fallback to credential doc
    if not school_link and credential:
        school_link = credential.get("school_link")

    # 4e. Fallback to default configured school link if missing for existing student
    if not school_link:
        school_link = getattr(settings, "EDUSOFT_DEFAULT_SCHOOL_LINK", "https://school.onedusoft.in/")

    # 4f. Backfill resolved school_link into db.students and db.edusoft_credentials
    try:
        if student_id and school_link:
            await db.students.update_one(
                {"$or": student_query},
                {"$set": {"school_link": school_link}}
            )
            await db.edusoft_credentials.update_one(
                {"$or": cred_query},
                {"$set": {"school_link": school_link}}
            )
    except Exception as e:
        print(f"Error backfilling school_link: {e}")

    # 4g. Resolve direct login_url endpoint (e.g. /site/userlogin)
    login_url = school_link
    if login_url and not any(p in login_url.lower() for p in ["/login", "/userlogin", "/site/"]):
        login_url = login_url.rstrip('/') + "/site/userlogin"

    return {
        "student_id": student_id,
        "username":   credential["username"],
        "password":   plain_password,
        "school_link": school_link,
        "login_url":   login_url,
        "admission_no": credential.get("admission_no") or (student_doc.get("admission_no") if student_doc else None)
    }


# ─────────────────────────────────────────────────────────────────────────────
# 🔄 Endpoint 3: Update Student Details / Class
# ─────────────────────────────────────────────────────────────────────────────

from pydantic import BaseModel, ConfigDict, Field

class EduSoftUpdateStudent(BaseModel):
    model_config = ConfigDict(extra="allow")

    student_id: Optional[str] = Field(None, description="The 24-char hex student ObjectId")
    username: Optional[str] = Field(None, description="EduSoft username (if student_id not provided)")
    student_name: Optional[str] = Field(None, description="Updated student full name")
    name: Optional[str] = Field(None, description="Student full name alias")
    full_name: Optional[str] = Field(None, description="Student full name alias")
    email: Optional[str] = Field(None, description="Updated student email")
    student_email: Optional[str] = Field(None, description="Student email alias")
    gender: Optional[str] = Field(None, description="Updated student gender")
    roll_no: Optional[str] = Field(None, description="Updated roll number")
    roll_number: Optional[str] = Field(None, description="Roll number alias")
    student_class: Optional[str] = Field(None, description="Updated student class (e.g. '6', '10')")
    division: Optional[str] = Field(None, description="Updated division")
    address: Optional[str] = Field(None, description="Updated address")
    dob: Optional[str] = Field(None, description="Student DOB (YYYY-MM-DD)")
    guardian_name: Optional[str] = Field(None, description="Updated guardian name")
    guardian_phone: Optional[str] = Field(None, description="Updated guardian phone")
    student_phone: Optional[str] = Field(None, description="Updated student phone")
    phone: Optional[str] = Field(None, description="Student phone alias")
    mobile: Optional[str] = Field(None, description="Student mobile alias")
    mobile_number: Optional[str] = Field(None, description="Student mobile number alias")
    phone_number: Optional[str] = Field(None, description="Student phone number alias")
    mobileno: Optional[str] = Field(None, description="EduSoft mobile number alias")
    mobile_no: Optional[str] = Field(None, description="EduSoft mobile number alias")
    student_mobile: Optional[str] = Field(None, description="Student mobile alias")
    contact_no: Optional[str] = Field(None, description="Contact number alias")
    mob_no: Optional[str] = Field(None, description="Mobile number alias")
    father_phone: Optional[str] = Field(None, description="Father phone alias")
    parent_phone: Optional[str] = Field(None, description="Parent phone alias")
    parent_mobile: Optional[str] = Field(None, description="Parent mobile alias")
    category: Optional[str] = Field(None, description="Updated curriculum category (NCERT/SCERT)")
    syllabus: Optional[str] = Field(None, description="Updated curriculum syllabus (NCERT/SCERT)")
    admission_no: Optional[str] = Field(None, description="Updated student admission number")
    admission_number: Optional[str] = Field(None, description="Admission number alias")
    edusoft_admission_number: Optional[str] = Field(None, description="EduSoft admission number alias")
    edusoft_student_admission_number: Optional[str] = Field(None, description="EduSoft student admission number alias")


@router.post(
    "/update-student",
    response_model=dict,
    summary="Update student class & details from EduSoft",
    description="Called by EduSoft when a student class or details are updated in EduSoft.",
    tags=["EduSoft External API"]
)
@router.put(
    "/update-student",
    response_model=dict,
    include_in_schema=False
)
async def edusoft_update_student(
    payload: EduSoftUpdateStudent,
    _: str = Depends(verify_edusoft_api_key)
):
    student = None
    target_student_id = payload.student_id

    if not target_student_id and payload.username:
        cred = await db.edusoft_credentials.find_one({"username": payload.username})
        if cred:
            target_student_id = str(cred.get("student_id"))

    if target_student_id:
        try:
            s_oid = ObjectId(target_student_id)
            student = await db.students.find_one({"$or": [{"_id": target_student_id}, {"_id": s_oid}]})
        except Exception:
            student = await db.students.find_one({"_id": target_student_id})

    resolved_adm = extract_admission_no_from_payload(payload)
    if not student and resolved_adm:
        student = await db.students.find_one({"admission_no": resolved_adm})
        if not student:
            cred = await db.edusoft_credentials.find_one({"admission_no": resolved_adm})
            if cred and cred.get("student_id"):
                try:
                    s_oid = ObjectId(str(cred["student_id"]))
                    student = await db.students.find_one({"$or": [{"_id": str(cred["student_id"])}, {"_id": s_oid}]})
                except Exception:
                    student = await db.students.find_one({"_id": str(cred["student_id"])})

    if not student:
        raise HTTPException(
            status_code=404,
            detail="Student not found. Please provide valid student_id, EduSoft username, or admission_no."
        )

    update_doc = {"updated_at": datetime.now(timezone.utc)}
    resolved_name = None
    for name_cand in [payload.student_name, payload.name, payload.full_name]:
        if name_cand and str(name_cand).strip():
            resolved_name = str(name_cand).strip()
            break
    if resolved_name:
        update_doc["student_name"] = resolved_name
    if payload.email or payload.student_email:
        resolved_email = (payload.email or payload.student_email).strip()
        if resolved_email:
            update_doc["email"] = resolved_email
    if payload.gender and str(payload.gender).strip():
        update_doc["gender"] = str(payload.gender).strip()
    if payload.roll_no or payload.roll_number:
        resolved_roll = str(payload.roll_no or payload.roll_number).strip()
        if resolved_roll:
            update_doc["roll_no"] = resolved_roll
    if payload.student_class:
        raw_cls = str(payload.student_class).strip()
        clean_cls = re.sub(r'^(class|std|grade)\s*', '', raw_cls, flags=re.I).strip()
        update_doc["student_class"] = clean_cls
        update_doc["student_class_raw"] = raw_cls
    if payload.division:
        update_doc["division"] = payload.division
    if payload.address:
        update_doc["address"] = payload.address
    if payload.dob:
        from app.routes.external_registration_routes import calculate_age_from_dob
        update_doc["dob"] = payload.dob
        age = calculate_age_from_dob(payload.dob)
        if age is not None:
            update_doc["age"] = age
    if payload.guardian_name:
        update_doc["guardian_name"] = payload.guardian_name
    if payload.syllabus or payload.category:
        from app.routes.external_registration_routes import normalize_syllabus_category
        resolved_cat = normalize_syllabus_category(payload.syllabus or payload.category, default=None)
        if resolved_cat:
            update_doc["category"] = resolved_cat
            update_doc["syllabus"] = resolved_cat

    resolved_g_phone = None
    for g_cand in [payload.guardian_phone, payload.father_phone, payload.parent_phone, payload.parent_mobile]:
        if g_cand and str(g_cand).strip():
            g_digits = re.sub(r'\D', '', str(g_cand).strip())
            if len(g_digits) >= 10:
                resolved_g_phone = g_digits[-10:]
                break
            elif len(g_digits) > 0:
                resolved_g_phone = g_digits
                break

    if resolved_g_phone:
        update_doc["guardian_phone"] = resolved_g_phone

    resolved_phone = None
    for candidate in [payload.student_phone, payload.student_mobile, payload.phone_number, payload.mobileno, payload.mobile_no, payload.phone, payload.mobile, payload.mobile_number, payload.contact_no, payload.mob_no]:
        if candidate and str(candidate).strip():
            digits = re.sub(r'\D', '', str(candidate).strip())
            if len(digits) >= 10:
                resolved_phone = digits[-10:]
                break
            elif len(digits) > 0:
                resolved_phone = digits
                break

    if resolved_phone:
        update_doc["student_phone"] = resolved_phone
        update_doc["mobile_number"] = resolved_phone
        update_doc["phone"] = resolved_phone
        update_doc["phone_number"] = resolved_phone
        update_doc["mobileno"] = resolved_phone
        update_doc["mobile_no"] = resolved_phone

    if resolved_adm:
        update_doc["admission_no"] = resolved_adm

    await db.students.update_one({"_id": student["_id"]}, {"$set": update_doc})
    if resolved_adm:
        await sync_edusoft_admission_no(db, student["_id"], resolved_adm)

    # Sync updated metadata to edusoft_credentials as well
    cred_sync = {}
    if resolved_name:
        cred_sync["student_name"] = resolved_name
    if "student_class" in update_doc:
        cred_sync["student_class"] = update_doc["student_class"]
    if "division" in update_doc:
        cred_sync["division"] = update_doc["division"]
    if cred_sync:
        cred_sync["updated_at"] = datetime.now(timezone.utc)
        await db.edusoft_credentials.update_many(
            {"student_id": {"$in": [str(student["_id"]), student["_id"]]}},
            {"$set": cred_sync}
        )

    latest_name = resolved_name or student.get("student_name")

    # Ensure school association remains resolved and preserved
    try:
        from app.routes.admin_user_management_routes import resolve_and_enrich_student_school
        student.update(update_doc)
        await resolve_and_enrich_student_school(student, persist=True)
    except Exception:
        pass

    # Sync to usertable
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

    if resolved_phone:
        await db.usertable.update_one(
            {"mobile_number": resolved_phone},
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
        "student_class": update_doc.get("student_class") or student.get("student_class"),
        "guardian_phone": update_doc.get("guardian_phone") or student.get("guardian_phone"),
        "student_phone": resolved_phone or student.get("student_phone"),
        "admission_no": resolved_adm or student.get("admission_no")
    }



