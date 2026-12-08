from fastapi import APIRouter, Form, HTTPException, Depends, File, UploadFile, Query
from app.models.user_models import UserCreate, Student, UserTypeRequest, StudentUpdate, MobileChangeRequest
from app.models.answer_models import AnswerRequest
from app.models.career_models import CareerAnalyzer
from app.core.database import db
from datetime import datetime, timezone
from bson import ObjectId
from typing import Dict, List, Optional, Union
import re
import os
import random
import shutil
import uuid
from app.utils.user_auth import get_current_user, admin_or_user, create_user_token
from app.utils.admin_auth import get_current_admin, require_permission
from fastapi import HTTPException
from datetime import datetime, timezone
from fastapi import BackgroundTasks
from app.services.future_study_service import generate_and_store_future_study
from app.utils.question_evaluator import evaluate_question_answer
from app.utils.timezone_utils import get_ist_now, to_ist_iso
from app.utils.crypto import resolve_admission_no


router = APIRouter(tags=["User"])

UPLOAD_DIR = "app/static/uploads/student_images"
os.makedirs(UPLOAD_DIR, exist_ok=True)


# --------------------- Student Registration -------------------------
@router.post("/register-student")
async def register_student(
    student_name: str = Form(...),
    dob: str = Form(...),
    student_class: str = Form(...),
    age: str = Form(...),
    address: str = Form(...),
    guardian_name: str = Form(...),
    parent_mobile: Optional[str] = Form(None),
    parent_mobile_query: Optional[str] = Query(None, alias="parent_mobile"),
    profile_image: Union[UploadFile, str, None] = File(None),
    school_id: Optional[str] = Form(None),
    syllabus: Optional[str] = Form(None),
    syllabus_spaced: Optional[str] = Form(None, alias="syllabus "),
    current=Depends(admin_or_user)
):
    actual_syllabus = syllabus or syllabus_spaced
    if not actual_syllabus:
        raise HTTPException(status_code=400, detail="Syllabus is required")
        
    if actual_syllabus.upper() not in ["NCERT", "SCERT"]:
        raise HTTPException(status_code=400, detail="Syllabus must be either NCERT or SCERT")
        
    usertype = current.get("usertype")
    is_user = usertype == "student"

    effective_parent_mobile = (parent_mobile or parent_mobile_query or "").strip()
    if not effective_parent_mobile and usertype == "parent":
        effective_parent_mobile = str(current.get("sub") or "").strip()

    if usertype == "parent" and not effective_parent_mobile:
        raise HTTPException(status_code=400, detail="Parent mobile is required")

    image_url = None
    if profile_image and not isinstance(profile_image, str):
        file_extension = os.path.splitext(profile_image.filename)[1]
        file_name = f"{uuid.uuid4()}{file_extension}"
        file_path = os.path.join(UPLOAD_DIR, file_name)
        
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(profile_image.file, buffer)
        
        image_url = f"uploads/student_images/{file_name}"

    basic_plan = await db.subscription_plans.find_one({"_id": "basic"})
    initial_buckets = basic_plan.get("buckets", {}) if basic_plan else {
        "exam_balance": 1,
        "voice_balance_mins": 2,
        "tutor_balance_qs": 5,
        "class_balance": 0
    }

    st_mobile_number = current.get("sub") if usertype == "student" else None
    
    # ── Check if student already exists ──
    existing_student = None

    # 1. If student is self-registering with their own phone, match by student phone
    if st_mobile_number:
        clean_st = re.sub(r'\D', '', str(st_mobile_number).strip())
        cands = list(filter(None, {st_mobile_number, clean_st, clean_st[-10:] if len(clean_st) >= 10 else None}))
        existing_student = await db.students.find_one({
            "$or": [
                {"student_phone": {"$in": cands}},
                {"mobile_number": {"$in": cands}},
                {"phone": {"$in": cands}},
                {"phone_number": {"$in": cands}},
                {"mobileno": {"$in": cands}},
                {"mobile_no": {"$in": cands}}
            ]
        })

    # 2. If student is self-registering and claiming an existing student created by their parent
    if not existing_student and usertype == "student" and effective_parent_mobile and student_name and dob:
        clean_p = re.sub(r'\D', '', str(effective_parent_mobile).strip())
        p_cands = list(filter(None, {effective_parent_mobile, clean_p, clean_p[-10:] if len(clean_p) >= 10 else None}))
        existing_student = await db.students.find_one({
            "student_name": {"$regex": f"^{re.escape(student_name.strip())}$", "$options": "i"},
            "dob": dob,
            "$or": [
                {"guardian_phone": {"$in": p_cands}},
                {"parent_mobile": {"$in": p_cands}},
                {"father_phone": {"$in": p_cands}},
                {"parent_phone": {"$in": p_cands}}
            ]
        })

    # 3. For parent/admin registration: duplicate check is strictly scoped to THIS parent's account
    if not existing_student and usertype != "student" and effective_parent_mobile and student_name:
        clean_p = re.sub(r'\D', '', str(effective_parent_mobile).strip())
        p_cands = list(filter(None, {effective_parent_mobile, clean_p, clean_p[-10:] if len(clean_p) >= 10 else None}))

        parent_scope = [
            {"guardian_phone": {"$in": p_cands}},
            {"parent_mobile": {"$in": p_cands}},
            {"father_phone": {"$in": p_cands}},
            {"parent_phone": {"$in": p_cands}}
        ]
        parent_user = await db.usertable.find_one({"mobile_number": {"$in": p_cands}})
        if parent_user and parent_user.get("student_ids"):
            parent_scope.append({"_id": {"$in": parent_user["student_ids"]}})

        name_match = {"student_name": {"$regex": f"^{re.escape(student_name.strip())}$", "$options": "i"}}

        if dob and str(dob).strip():
            existing_student = await db.students.find_one({
                "$and": [
                    {"$or": parent_scope},
                    name_match,
                    {"dob": str(dob).strip()}
                ]
            })
        elif school_id:
            existing_student = await db.students.find_one({
                "$and": [
                    {"$or": parent_scope},
                    name_match,
                    {"school_id": school_id}
                ]
            })
        else:
            existing_student = await db.students.find_one({
                "$and": [
                    {"$or": parent_scope},
                    name_match
                ]
            })

    if existing_student:
        student_oid = existing_student["_id"]
        update_fields = {
            "student_class": student_class,
            "syllabus": actual_syllabus.upper(),
            "updated_at": datetime.now(timezone.utc)
        }
        if address: update_fields["address"] = address
        if age: update_fields["age"] = age
        if guardian_name: update_fields["guardian_name"] = guardian_name
        if effective_parent_mobile:
            update_fields["guardian_phone"] = effective_parent_mobile
            update_fields["parent_mobile"] = effective_parent_mobile
        if image_url: update_fields["image_url"] = image_url
        if school_id: update_fields["school_id"] = school_id
        if st_mobile_number:
            update_fields["student_phone"] = st_mobile_number
            update_fields["mobile_number"] = st_mobile_number
            update_fields["phone_number"] = st_mobile_number
            update_fields["is_user"] = True

        await db.students.update_one({"_id": student_oid}, {"$set": update_fields})
        from app.services.edusoft_sync_service import schedule_edusoft_student_sync
        schedule_edusoft_student_sync(db, student_oid, update_fields)
    else:
        # 1️⃣ Create student document
        student_doc = {
            "student_name": student_name,
            "dob": dob,
            "student_class": student_class,
            "age": age,
            "address": address,
            "guardian_name": guardian_name,
            "guardian_phone": effective_parent_mobile or None,
            "parent_mobile": effective_parent_mobile or None,
            "student_phone": st_mobile_number,
            "mobile_number": st_mobile_number,
            "phone_number": st_mobile_number,
            "mobileno": st_mobile_number,
            "mobile_no": st_mobile_number,
            "image_url": image_url,
            "created_at": datetime.now(timezone.utc),
            "subscription": {"current_tier": "basic", "last_recharge_date": None},
            "usage_buckets": initial_buckets,
            "is_user": is_user,
            "is_new_user": True,
            "school_id": school_id,
            "syllabus": actual_syllabus.upper()
        }
        result = await db.students.insert_one(student_doc)
        student_oid = result.inserted_id

    # 2️⃣ Parent registers student
    if usertype != "student" and effective_parent_mobile:
        await db.usertable.update_one(
            {"mobile_number": effective_parent_mobile},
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

    # 3️⃣ Student self-registers
    elif usertype == "student":
        await db.usertable.update_one(
            {"mobile_number": current["sub"]},
            {
                "$set": {
                    "student_id": student_oid,
                    "student_name": student_name,
                    "updated_at": datetime.now(timezone.utc)
                },
                "$setOnInsert": {
                    "usertype": "student",
                    "created_at": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )

    return {
        "status_code": 200,
        "message": "Student registered successfully",
        "student_id": str(student_oid),
        "is_user": is_user,
        "parent_mobile": effective_parent_mobile
    }


# --------------------- Public Student Registration (No Auth) -------------------------
@router.post("/register-student-public")
async def register_student_public(
    student_name: str = Form(...),
    dob: str = Form(...),
    student_class: str = Form(...),
    age: str = Form(...),
    address: str = Form(...),
    guardian_name: str = Form(...),
    parent_mobile: Optional[str] = Form(None),
    parent_mobile_query: Optional[str] = Query(None, alias="parent_mobile"),
    profile_image: Union[UploadFile, str, None] = File(None),
    school_id: Optional[str] = Form(None),
    syllabus: Optional[str] = Form(None),
    syllabus_spaced: Optional[str] = Form(None, alias="syllabus "),
):
    """
    Public endpoint for parents to register students without logging in first.
    """
    effective_parent_mobile = (parent_mobile or parent_mobile_query or "").strip()
    if not effective_parent_mobile:
        raise HTTPException(status_code=400, detail="Parent mobile is required")

    actual_syllabus = syllabus or syllabus_spaced
    if not actual_syllabus:
        raise HTTPException(status_code=400, detail="Syllabus is required")
        
    if actual_syllabus.upper() not in ["NCERT", "SCERT"]:
        raise HTTPException(status_code=400, detail="Syllabus must be either NCERT or SCERT")

    # 1️⃣ Handle Image Upload
    image_url = None
    if profile_image and not isinstance(profile_image, str):
        file_extension = os.path.splitext(profile_image.filename)[1]
        file_name = f"{uuid.uuid4()}{file_extension}"
        file_path = os.path.join(UPLOAD_DIR, file_name)
        
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(profile_image.file, buffer)
        
        image_url = f"uploads/student_images/{file_name}"

    basic_plan = await db.subscription_plans.find_one({"_id": "basic"})
    initial_buckets = basic_plan.get("buckets", {}) if basic_plan else {
        "exam_balance": 1,
        "voice_balance_mins": 2,
        "tutor_balance_qs": 5,
        "class_balance": 0
    }

    # ── Check if student already exists strictly for THIS parent ──
    clean_p = re.sub(r'\D', '', str(effective_parent_mobile).strip())
    p_cands = list(filter(None, {effective_parent_mobile, clean_p, clean_p[-10:] if len(clean_p) >= 10 else None}))

    parent_scope = [
        {"guardian_phone": {"$in": p_cands}},
        {"parent_mobile": {"$in": p_cands}},
        {"father_phone": {"$in": p_cands}},
        {"parent_phone": {"$in": p_cands}}
    ]
    parent_user = await db.usertable.find_one({"mobile_number": {"$in": p_cands}})
    if parent_user and parent_user.get("student_ids"):
        parent_scope.append({"_id": {"$in": parent_user["student_ids"]}})

    name_match = {"student_name": {"$regex": f"^{re.escape(student_name.strip())}$", "$options": "i"}}

    existing_student = None
    if dob and str(dob).strip():
        existing_student = await db.students.find_one({
            "$and": [
                {"$or": parent_scope},
                name_match,
                {"dob": str(dob).strip()}
            ]
        })
    elif school_id:
        existing_student = await db.students.find_one({
            "$and": [
                {"$or": parent_scope},
                name_match,
                {"school_id": school_id}
            ]
        })
    else:
        existing_student = await db.students.find_one({
            "$and": [
                {"$or": parent_scope},
                name_match
            ]
        })

    if existing_student:
        student_oid = existing_student["_id"]
        update_fields = {
            "student_class": student_class,
            "syllabus": actual_syllabus.upper(),
            "updated_at": datetime.now(timezone.utc)
        }
        if address: update_fields["address"] = address
        if age: update_fields["age"] = age
        if guardian_name: update_fields["guardian_name"] = guardian_name
        if effective_parent_mobile:
            update_fields["guardian_phone"] = effective_parent_mobile
            update_fields["parent_mobile"] = effective_parent_mobile
        if image_url: update_fields["image_url"] = image_url
        if school_id: update_fields["school_id"] = school_id

        await db.students.update_one({"_id": student_oid}, {"$set": update_fields})
        from app.services.edusoft_sync_service import schedule_edusoft_student_sync
        schedule_edusoft_student_sync(db, student_oid, update_fields)
    else:
        # 2️⃣ Create Student Document
        student_doc = {
            "student_name": student_name,
            "dob": dob,
            "student_class": student_class,
            "age": age,
            "address": address,
            "guardian_name": guardian_name,
            "guardian_phone": effective_parent_mobile,
            "parent_mobile": effective_parent_mobile,
            "image_url": image_url,
            "created_at": datetime.now(timezone.utc),
            "subscription": {"current_tier": "basic", "last_recharge_date": None},
            "usage_buckets": initial_buckets,
            "is_user": False,
            "is_new_user": True,
            "school_id": school_id,
            "syllabus": actual_syllabus.upper()
        }
        result = await db.students.insert_one(student_doc)
        student_oid = result.inserted_id

    # 3️⃣ Create or Link Parent Account
    await db.usertable.update_one(
        {"mobile_number": effective_parent_mobile},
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

    return {
        "status_code": 200,
        "message": "Student registered successfully (Public)",
        "student_id": str(student_oid),
        "parent_mobile": effective_parent_mobile
    }



@router.put("/update-student/{student_id}")
async def update_student(
    student_id: str,
    student_name: Optional[str] = Form(None),
    dob: Optional[str] = Form(None),
    student_class: Optional[str] = Form(None),
    age: Optional[str] = Form(None),
    address: Optional[str] = Form(None),
    guardian_name: Optional[str] = Form(None),
    school_id: Optional[str] = Form(None),
    syllabus: Optional[str] = Form(None),
    syllabus_spaced: Optional[str] = Form(None, alias="syllabus "),
    profile_image: Union[UploadFile, str, None] = File(None),
    current=Depends(admin_or_user)
):
    # 🔐 Validate student_id
    try:
        student_oid = ObjectId(student_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid student_id")

    # 🔄 Extract only provided fields
    update_data = {}
    if student_name is not None: update_data["student_name"] = student_name
    if dob is not None: update_data["dob"] = dob
    if student_class is not None: update_data["student_class"] = student_class
    if age is not None: 
        if not age.isdigit():
            raise HTTPException(status_code=400, detail="Age must be numeric")
        update_data["age"] = age
    if address is not None: update_data["address"] = address
    if guardian_name is not None: update_data["guardian_name"] = guardian_name
    if school_id is not None: update_data["school_id"] = school_id
    
    actual_syllabus = syllabus or syllabus_spaced
    if actual_syllabus is not None: 
        if actual_syllabus.upper() not in ["NCERT", "SCERT"]:
            raise HTTPException(status_code=400, detail="Syllabus must be either NCERT or SCERT")
        update_data["syllabus"] = actual_syllabus.upper()

    if profile_image and not isinstance(profile_image, str):
        file_extension = os.path.splitext(profile_image.filename)[1]
        file_name = f"{uuid.uuid4()}{file_extension}"
        file_path = os.path.join(UPLOAD_DIR, file_name)
        
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(profile_image.file, buffer)
        
        update_data["image_url"] = f"uploads/student_images/{file_name}"

    if not update_data:
        raise HTTPException(status_code=400, detail="No fields provided to update")

    update_data["updated_at"] = datetime.now(timezone.utc)

    result = await db.students.update_one(
        {"_id": student_oid},
        {"$set": update_data}
    )

    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Student not found")

    from app.services.edusoft_sync_service import schedule_edusoft_student_sync
    schedule_edusoft_student_sync(db, student_oid, update_data)

    return {
        "status_code": 200,
        "message": "Student details updated successfully",
        "student_id": student_id
    }

def serialize_mongo_doc(doc):
    """
    Recursively convert ObjectId to str in a document (dict) or list,
    and convert datetimes and timestamps to Indian Standard Time (IST).
    """
    if isinstance(doc, list):
        return [serialize_mongo_doc(item) for item in doc]
    if isinstance(doc, dict):
        res = {}
        for k, v in doc.items():
            if k in ("created_at", "completed_at", "evaluated_at", "timestamp", "timestamp_utc", "date") and v:
                res[k] = to_ist_iso(v)
            else:
                res[k] = serialize_mongo_doc(v)
        return res
    if isinstance(doc, ObjectId):
        return str(doc)
    if isinstance(doc, (datetime, )):
        return to_ist_iso(doc)
    return doc

# --------------------- Fetch Parent Details -------------------------
async def enrich_edusoft_flag(students: list) -> list:
    """Attach `is_edusoft_registered`, `edusoft_student_admission_number`, and `edusoft_student_id` to each serialized student dict."""
    if not students:
        return students

    sid_candidates = []
    for s in students:
        sid = str(s.get("_id") or "").strip()
        if sid:
            sid_candidates.append(sid)
            if ObjectId.is_valid(sid):
                sid_candidates.append(ObjectId(sid))

    edusoft_creds_by_sid = {}
    if sid_candidates:
        cursor = db.edusoft_credentials.find(
            {
                "student_id": {"$in": sid_candidates},
                "registered_via": {"$ne": "auto_provisioned"}
            },
            {"student_id": 1, "username": 1, "admission_no": 1, "admission_number": 1, "admissionNo": 1, "adm_no": 1}
        )
        async for doc in cursor:
            if doc.get("student_id") is not None:
                edusoft_creds_by_sid[str(doc["student_id"])] = doc

    for s in students:
        sid = str(s.get("_id") or "").strip()
        reg_via = str(s.get("registered_via") or "").strip().lower()
        cred = edusoft_creds_by_sid.get(sid) or {}
        s["is_edusoft_registered"] = bool(
            reg_via in ("external_api", "edusoft_api") or sid in edusoft_creds_by_sid
        )
        s["edusoft_student_admission_number"] = resolve_admission_no(
            s.get("edusoft_student_admission_number"),
            s.get("edusoft_admission_number"),
            s.get("admission_no"),
            s.get("admission_number"),
            s.get("admissionNo"),
            s.get("adm_no"),
            cred.get("admission_no"),
            cred.get("admission_number"),
            cred.get("admissionNo"),
            cred.get("adm_no"),
        )
        for duplicate_adm_key in ("admission_no", "admission_number", "edusoft_admission_number", "admissionNo", "adm_no"):
            s.pop(duplicate_adm_key, None)
        raw_edusoft_sid = cred.get("username") or s.get("edusoft_student_id")
        s["edusoft_student_id"] = str(raw_edusoft_sid).strip() if raw_edusoft_sid is not None and str(raw_edusoft_sid).strip() else None
    return students


@router.get("/parent")
async def get_parent_details(
    current_user: dict = Depends(get_current_user)
):
    """
    Fetch details for the currently logged-in parent.
    Mobile number is extracted from the JWT token.
    Automatically links and returns all students connected to this parent/guardian number.
    """
    mobile_number = current_user.get("sub")
    clean_p = re.sub(r'\D', '', str(mobile_number).strip())
    p_candidates = list(filter(None, {mobile_number, clean_p, clean_p[-10:] if len(clean_p) >= 10 else None}))
    
    user_record = await db.usertable.find_one({"mobile_number": {"$in": p_candidates}})
    existing_sids = user_record.get("student_ids", []) if user_record else []

    query_list = [
        {"guardian_phone": {"$in": p_candidates}},
        {"parent_mobile": {"$in": p_candidates}},
        {"father_phone": {"$in": p_candidates}},
        {"parent_phone": {"$in": p_candidates}}
    ]
    if existing_sids:
        query_list.append({"_id": {"$in": existing_sids}})

    cursor = db.students.find({"$or": query_list})
    raw_students = await cursor.to_list(length=None)

    # Filter out students whose guardian phone belongs to a different parent
    valid_students = []
    for s in raw_students:
        g_phone = s.get("guardian_phone") or s.get("parent_mobile") or s.get("father_phone") or s.get("parent_phone")
        if not g_phone:
            valid_students.append(s)
        else:
            clean_g = re.sub(r'\D', '', str(g_phone).strip())
            g_cands = {str(g_phone).strip(), clean_g, clean_g[-10:] if len(clean_g) >= 10 else ""}
            if any(cand in p_candidates for cand in g_cands if cand):
                valid_students.append(s)
    raw_students = valid_students

    # If students were found, ensure usertable is synced with all student_ids
    if raw_students:
        found_oids = [s["_id"] for s in raw_students]
        await db.usertable.update_one(
            {"mobile_number": mobile_number},
            {
                "$set": {
                    "usertype": "parent",
                    "updated_at": datetime.now(timezone.utc)
                },
                "$addToSet": {
                    "student_ids": {"$each": found_oids}
                },
                "$setOnInsert": {
                    "created_at": datetime.now(timezone.utc)
                }
            },
            upsert=True
        )

    # Ensure all parent's students have their school association resolved
    if raw_students:
        try:
            from app.routes.admin_user_management_routes import resolve_and_enrich_student_school
            for st in raw_students:
                await resolve_and_enrich_student_school(st, persist=False)
        except Exception:
            pass

    students = [serialize_mongo_doc(doc) for doc in raw_students]
    await enrich_edusoft_flag(students)
    return {"status_code": 200, "parent_number": mobile_number, "students": students}


# --------------------- Fetch Student Profile (Logged-in Student) -------------------------
@router.get("/student/profile")
@router.get("/student/me")
@router.get("/student")
async def get_current_student_profile(
    current_user: dict = Depends(get_current_user)
):
    """
    Fetch complete student details for the currently logged-in student.
    Identifies the student either from token student_id or from student phone number.
    """
    student_id = current_user.get("student_id")
    student = None
    if student_id:
        try:
            student = await db.students.find_one({"_id": ObjectId(student_id)})
        except Exception:
            pass
        if not student:
            student = await db.students.find_one({"_id": student_id})

    if not student:
        mobile_number = current_user.get("sub")
        clean_st = re.sub(r'\D', '', str(mobile_number).strip())
        st_cands = list(filter(None, {mobile_number, clean_st, clean_st[-10:] if len(clean_st) >= 10 else None}))
        student = await db.students.find_one({
            "$or": [
                {"student_phone": {"$in": st_cands}},
                {"mobile_number": {"$in": st_cands}},
                {"phone": {"$in": st_cands}},
                {"phone_number": {"$in": st_cands}},
                {"mobileno": {"$in": st_cands}},
                {"mobile_no": {"$in": st_cands}}
            ]
        })

    if not student:
        raise HTTPException(status_code=404, detail="Student profile not found")

    # Resolve school association
    try:
        from app.routes.admin_user_management_routes import resolve_and_enrich_student_school
        await resolve_and_enrich_student_school(student, persist=True)
    except Exception:
        if student.get("school_id") and not student.get("school_name"):
            try:
                school = await db.schools.find_one({"_id": ObjectId(student["school_id"])})
                if not school:
                    school = await db.schools.find_one({"_id": str(student["school_id"])})
                if school:
                    student["school_name"] = school.get("name")
            except Exception:
                pass

    serialized = serialize_mongo_doc(student)
    await enrich_edusoft_flag([serialized])
    return {
        "status_code": 200,
        "student": serialized,
        "subscription": serialized.get("subscription"),
        "usage_buckets": serialized.get("usage_buckets")
    }


@router.post("/change-mobile")
async def change_mobile(
    data: MobileChangeRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Change the parent's mobile number after OTP verification.
    """
    old_mobile = current_user.get("sub")
    new_mobile = data.new_mobile_number

    if old_mobile == new_mobile:
        raise HTTPException(status_code=400, detail="New mobile number must be different from the old one")

    # 1️⃣ Verify OTP for the NEW mobile number
    otp_record = await db.otps.find_one({"mobile_number": new_mobile})
    if not otp_record:
        raise HTTPException(status_code=400, detail="OTP not found for the new mobile number")

    if otp_record.get("otp") != data.otp:
        raise HTTPException(status_code=400, detail="Invalid OTP")

    expiry_time = otp_record.get("expiry")
    if expiry_time.tzinfo is None:
        expiry_time = expiry_time.replace(tzinfo=timezone.utc)

    if expiry_time < datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="OTP expired")

    # 2️⃣ Check if the new mobile number is already in use
    existing_user = await db.usertable.find_one({"mobile_number": new_mobile})
    if existing_user:
        raise HTTPException(status_code=400, detail="New mobile number is already registered")

    # 3️⃣ Update usertable
    result = await db.usertable.update_one(
        {"mobile_number": old_mobile},
        {"$set": {
            "mobile_number": new_mobile,
            "updated_at": datetime.now(timezone.utc)
        }}
    )

    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User record not found")

    # 4️⃣ Update OTP table (optional, but keep things clean)
    await db.otps.delete_one({"mobile_number": new_mobile}) # OTP is used
    await db.otps.update_one(
        {"mobile_number": old_mobile},
        {"$set": {"mobile_number": new_mobile}}
    )

    # 5️⃣ Generate NEW access token
    usertype = current_user.get("usertype", "parent")
    new_token = create_user_token(mobile_number=new_mobile, usertype=usertype)

    return {
        "status_code": 200,
        "message": "Mobile number updated successfully",
        "new_mobile_number": new_mobile,
        "access_token": new_token,
        "token_type": "bearer"
    }


@router.post("/set-usertype")
async def set_usertype(
    data: UserTypeRequest,
    current_user: dict = Depends(get_current_user)
):
    # 1️⃣ Check OTP record
    record = await db.otps.find_one({"mobile_number": data.mobile_number})
    if not record:
        return {"status_code": 400, "message": "User not found"}

    # 2️⃣ Update OTP table
    await db.otps.update_one(
        {"mobile_number": data.mobile_number},
        {"$set": {"usertype": data.usertype}}
    )

    clean_m = re.sub(r'\D', '', str(data.mobile_number).strip())
    candidates = list(filter(None, {data.mobile_number, clean_m, clean_m[-10:] if len(clean_m) >= 10 else None}))
    student_id = None

    usertable_update = {
        "usertype": data.usertype,
        "updated_at": datetime.now(timezone.utc)
    }

    # If student, link student record
    if data.usertype == "student":
        student_match = await db.students.find_one({
            "$or": [
                {"student_phone": {"$in": candidates}},
                {"mobile_number": {"$in": candidates}},
                {"phone": {"$in": candidates}},
                {"phone_number": {"$in": candidates}},
                {"mobileno": {"$in": candidates}},
                {"mobile_no": {"$in": candidates}}
            ]
        })
        if student_match:
            student_id = str(student_match["_id"])
            usertable_update["student_id"] = student_match["_id"]
            usertable_update["student_name"] = student_match.get("student_name")

    # If parent, link all guardian students
    elif data.usertype == "parent":
        g_students = await db.students.find({
            "$or": [
                {"guardian_phone": {"$in": candidates}},
                {"parent_mobile": {"$in": candidates}},
                {"father_phone": {"$in": candidates}},
                {"parent_phone": {"$in": candidates}}
            ]
        }).to_list(length=None)
        if g_students:
            s_oids = [s["_id"] for s in g_students]
            await db.usertable.update_one(
                {"mobile_number": data.mobile_number},
                {"$addToSet": {"student_ids": {"$each": s_oids}}},
                upsert=True
            )

    # 3️⃣ Update usertable
    await db.usertable.update_one(
        {"mobile_number": data.mobile_number},
        {
            "$set": usertable_update,
            "$setOnInsert": {
                "created_at": datetime.now(timezone.utc)
            }
        },
        upsert=True
    )

    # 4️⃣ 🔑 CREATE NEW ACCESS TOKEN
    access_token = create_user_token(
        mobile_number=data.mobile_number,
        usertype=data.usertype,
        student_id=student_id
    )

    return {
        "status_code": 200,
        "message": f"Usertype set to {data.usertype}",
        "usertype": data.usertype,
        "student_id": student_id,
        "access_token": access_token,
        "token_type": "bearer"
    }


# --------------------- Questions by Age -------------------------
@router.get("/student_questions")
async def get_questions_by_age(age: int = Query(...)):
    # Determine max questions per category based on age (Universal Model)
    if age <= 6:
        max_questions = 5
    elif age <= 11:
        max_questions = 7
    elif age <= 14:
        max_questions = 10
    else:
        max_questions = 12

    # Find questions where age_min <= age <= age_max
    query = {
        "$and": [
            {"age_min": {"$lte": age}},
            {"age_max": {"$gte": age}}
        ]
    }

    cursor = db.questions.find(query)
    questions = [serialize_mongo_doc(doc) for doc in await cursor.to_list(length=None)]

    # Group by category first
    category_map: Dict[str, List[dict]] = {}
    for q in questions:
        cat = q.get("category", "uncategorized")
        category_map.setdefault(cat, []).append(q)

    final_grouped: Dict[str, List[dict]] = {}

    # Rating question limit per category:
    # Minimum / Junior class (age <= 11): Max 1 rating question
    # Higher class (age > 11): Max 3 rating questions
    max_rating_allowed = 1 if age <= 11 else 3

    for cat, cat_questions in category_map.items():
        rating_qs = [q for q in cat_questions if q.get("type") == "rating"]
        non_rating_qs = [q for q in cat_questions if q.get("type") != "rating"]

        random.shuffle(rating_qs)
        random.shuffle(non_rating_qs)

        selected_rating = rating_qs[:max_rating_allowed]
        needed_non_rating = max_questions - len(selected_rating)
        selected_non_rating = non_rating_qs[:needed_non_rating]

        selected_questions = selected_rating + selected_non_rating

        if len(selected_questions) < max_questions and len(rating_qs) > len(selected_rating):
            extra_needed = max_questions - len(selected_questions)
            selected_questions.extend(rating_qs[len(selected_rating):len(selected_rating) + extra_needed])

        random.shuffle(selected_questions)
        
        for q in selected_questions:
            eval_meta = evaluate_question_answer(q, None)
            q_type = eval_meta["q_type"]
            options = eval_meta["options"]
            c_idx = eval_meta["verified_correct_index"]
            correct_ans = eval_meta["verified_correct_answer"]

            question_data = {
                "id": q["_id"],
                "text": q.get("text"),
            }

            if q_type == "image":
                raw_image = q.get("question_image") or q.get("image")
                if isinstance(raw_image, str):
                    cleaned_image = raw_image.strip()
                    question_image_val = cleaned_image if (cleaned_image and cleaned_image.lower() != "null") else None
                else:
                    question_image_val = None

                question_data["type"] = "image"
                question_data["question_image"] = question_image_val
                question_data["options"] = options
                question_data["correct_index"] = c_idx
                question_data["correct_answer"] = correct_ans
            elif q_type == "rating":
                question_data["type"] = "rating"
                question_data["age_min"] = q.get("age_min")
                question_data["age_max"] = q.get("age_max")
            else:
                question_data["type"] = "text"
                question_data["options"] = options
                question_data["correct_index"] = c_idx
                question_data["correct_answer"] = correct_ans

            final_grouped.setdefault(cat, []).append(question_data)

    return {
        "status_code": 200,
        "age": age,
        "categories": final_grouped
    }

# --------------------- Save Answer -------------------------
 



@router.post("/answers")
async def save_answers(payload: AnswerRequest,current_user: dict = Depends(get_current_user)):

    answers_list = []
    total_marks = 0
    rating_values = []

    # Process each question + answer
    for qid, ans in zip(payload.question_ids, payload.answers):
        try:
            q_oid = ObjectId(qid)
        except Exception:
            continue
        question = await db.questions.find_one({"_id": q_oid})
        if not question:
            continue

        eval_result = evaluate_question_answer(question, ans)
        q_type = eval_result["q_type"]
        is_correct = eval_result["is_correct"]
        verified_ci = eval_result["verified_correct_index"]
        verified_ca = eval_result["verified_correct_answer"]

        if q_type == "rating":
            try:
                rating_values.append(float(ans))
            except (ValueError, TypeError):
                pass
            mark = 0
        else:
            mark = 1 if is_correct else 0
            total_marks += mark

        answers_list.append({
            "question_id": qid,
            "answer_value": ans,
            "correct_index": verified_ci,
            "correct_answer": verified_ca,
            "type": q_type,
            "mark": mark
        })

    # Compute rating avg + add to total marks
    rating_avg = sum(rating_values) / len(rating_values) if rating_values else 0
    total_marks += rating_avg

    # ---------------------------------------
    # AUTO ATTEMPT & STATUS LOGIC
    # ---------------------------------------
    try:
        s_oid = ObjectId(payload.student_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid student_id format (must be 24-char hex)")

    existing_doc = await db.answers.find_one({"student_id": s_oid})

    if not existing_doc:
        # 🟢 First ever record for student
        attempt = 1
        new_doc = {
            "student_id": s_oid,
            "attempts": [
                {
                    "attempt": attempt,
                    "status": "in-progress",
                    "timestamp_utc": datetime.now(timezone.utc),
                    "categories": [{
                        "category": payload.category,
                        "total_marks": total_marks,
                        "answers": answers_list
                    }]
                }
            ]
        }
        await db.answers.insert_one(new_doc)

    else:
        # 🟡 Student already exists
        attempts = existing_doc.get("attempts", [])
        if not attempts:
            attempt = 1
        else:
            last_attempt = attempts[-1]
            attempt = last_attempt["attempt"]

            # If last attempt is completed → new attempt
            if last_attempt["status"] == "completed":
                attempt += 1
                await db.answers.update_one(
                    {"student_id": s_oid},
                    {"$push": {
                        "attempts": {
                            "attempt": attempt,
                            "status": "in-progress",
                            "timestamp_utc": datetime.now(timezone.utc),
                            "categories": []
                        }
                    }}
                )

        # Fetch latest document again after potential new attempt creation
        student_doc = await db.answers.find_one({"student_id": s_oid})
        active_attempt = next(
            (a for a in student_doc["attempts"] if a["attempt"] == attempt),
            None
        )

        if not active_attempt:
            raise HTTPException(status_code=500, detail="Attempt not found after update.")

        # Remove existing category if re-submitted
        updated_categories = [
            c for c in active_attempt.get("categories", [])
            if c["category"] != payload.category
        ]
        updated_categories.append({
            "category": payload.category,
            "total_marks": total_marks,
            "answers": answers_list
        })

        # Update DB
        await db.answers.update_one(
            {"student_id": s_oid, "attempts.attempt": attempt},
            {"$set": {"attempts.$.categories": updated_categories}}
        )

        # ---------------------------------------
        # AUTO MARK ATTEMPT AS COMPLETED
        # ---------------------------------------
        total_category_count = len(updated_categories)
        if total_category_count >= 8:  # if all 8 intelligence types answered
            await db.answers.update_one(
                {"student_id": s_oid, "attempts.attempt": attempt},
                {"$set": {"attempts.$.status": "completed"}}
            )
            pass

    return {
        "status_code": 200,
        "message": f"Answers saved for category '{payload.category}' (Attempt {attempt})",
        "rating_average": rating_avg,
        "total_marks": total_marks
    }



@router.get("/get_students")
async def get_students(admin=Depends(require_permission("User Management", "read"))):
    cursor = db.students.find({})
    students = await cursor.to_list(length=None)
    
    missing_mobile_sids = [s["_id"] for s in students if not (s.get("mobile_number") or s.get("phone") or s.get("mobile") or s.get("parent_mobile"))]
    mobile_map = {}
    if missing_mobile_sids:
        sid_str_list = [str(x) for x in missing_mobile_sids]
        u_cursor = db.usertable.find({
            "$or": [
                {"student_ids": {"$in": missing_mobile_sids}},
                {"student_ids": {"$in": sid_str_list}},
                {"student_id": {"$in": missing_mobile_sids}},
                {"student_id": {"$in": sid_str_list}}
            ]
        })
        async for u in u_cursor:
            m_num = u.get("mobile_number")
            if m_num:
                st_ids = u.get("student_ids", [])
                if not isinstance(st_ids, list):
                    st_ids = [st_ids]
                if u.get("student_id"):
                    st_ids.append(u.get("student_id"))
                for st_id in st_ids:
                    mobile_map[str(st_id)] = m_num

    for s in students:
        g_phone = str(s.get("guardian_phone") or s.get("parent_mobile") or "").strip()
        st_phone = str(
            s.get("student_phone") or
            s.get("phone_number") or
            s.get("mobileno") or
            s.get("mobile_no") or
            s.get("mobile_number") or
            s.get("phone") or
            s.get("mobile") or ""
        ).strip()

        resolved_num = st_phone if st_phone else None
        s["mobile_number"] = resolved_num
        s["student_phone"] = resolved_num
        s["phone_number"] = resolved_num
        s["mobileno"] = resolved_num

    serialized_students = [serialize_mongo_doc(doc) for doc in students]
    return {
        "status_code": 200,
        "students": serialized_students
    }


@router.get("/stats/student-usage-analytics")
async def get_student_usage_analytics_direct(
    days: int = 30,
    standard: Optional[str] = None,
    current_admin: dict = Depends(require_permission("Analytics", "read"))
):
    from app.routes.admin_stats_routes import get_student_usage_analytics
    return await get_student_usage_analytics(days=days, standard=standard, current_admin=current_admin)




@router.get("/student-detail/{student_id}")
async def get_student_detail(student_id: str, current=Depends(admin_or_user)):
    student = None
    try:
        s_oid = ObjectId(student_id)
        student = await db.students.find_one({"_id": s_oid})
    except Exception:
        pass

    if not student:
        student = await db.students.find_one({"_id": student_id})

    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    # Resolve school name if missing
    if student.get("school_id") and not student.get("school_name"):
        try:
            school = await db.schools.find_one({"_id": ObjectId(student["school_id"])})
            if not school:
                school = await db.schools.find_one({"_id": str(student["school_id"])})
            if school:
                student["school_name"] = school.get("name")
        except Exception:
            pass

    serialized_student = serialize_mongo_doc(student)
    await enrich_edusoft_flag([serialized_student])
    return {
        "status_code": 200,
        "student": serialized_student
    }




# ✅ Get all Users (Parents table)
@router.get("/get_users")
async def get_users(admin=Depends(require_permission("User Management", "read"))):
    cursor = db.usertable.find({})
    users = await cursor.to_list(length=None)
    serialized_users = [serialize_mongo_doc(doc) for doc in users]
    return {
        "status_code": 200,
        "users": serialized_users
    }


# ✅ Get all Login Attempts (OTP table)
@router.get("/get_logins")
async def get_logins(admin=Depends(require_permission("User Management", "read"))):
    cursor = db.otps.find({})
    logins = await cursor.to_list(length=None)
    serialized_logins = [serialize_mongo_doc(doc) for doc in logins]
    return {
        "status_code": 200,
        "logins": serialized_logins
    }


# --------------------- Career Analyzer Logic -------------------------

CAREER_PROFILES = [
    # Logical-Mathematical
    {
        "career": "Scientist",
        "primary_category": "Logical-Mathematical",
        "weights": {"logical-mathematical": 0.50, "naturalist": 0.30, "intrapersonal": 0.20}
    },
    {
        "career": "Engineer",
        "primary_category": "Logical-Mathematical",
        "weights": {"logical-mathematical": 0.50, "visual-spatial": 0.30, "bodily-kinesthetic": 0.20}
    },
    {
        "career": "Mathematician",
        "primary_category": "Logical-Mathematical",
        "weights": {"logical-mathematical": 0.65, "verbal-linguistic": 0.20, "intrapersonal": 0.15}
    },
    {
        "career": "Data Analyst",
        "primary_category": "Logical-Mathematical",
        "weights": {"logical-mathematical": 0.50, "verbal-linguistic": 0.30, "visual-spatial": 0.20}
    },
    {
        "career": "Software Developer",
        "primary_category": "Logical-Mathematical",
        "weights": {"logical-mathematical": 0.55, "visual-spatial": 0.25, "intrapersonal": 0.20}
    },

    # Visual-Spatial
    {
        "career": "Architect",
        "primary_category": "Visual-Spatial",
        "weights": {"visual-spatial": 0.55, "logical-mathematical": 0.30, "bodily-kinesthetic": 0.15}
    },
    {
        "career": "Designer",
        "primary_category": "Visual-Spatial",
        "weights": {"visual-spatial": 0.60, "interpersonal": 0.25, "verbal-linguistic": 0.15}
    },
    {
        "career": "Artist",
        "primary_category": "Visual-Spatial",
        "weights": {"visual-spatial": 0.60, "intrapersonal": 0.25, "bodily-kinesthetic": 0.15}
    },
    {
        "career": "Pilot",
        "primary_category": "Visual-Spatial",
        "weights": {"visual-spatial": 0.50, "bodily-kinesthetic": 0.35, "logical-mathematical": 0.15}
    },
    {
        "career": "Animator",
        "primary_category": "Visual-Spatial",
        "weights": {"visual-spatial": 0.60, "logical-mathematical": 0.20, "intrapersonal": 0.20}
    },

    # Bodily-Kinesthetic
    {
        "career": "Surgeon",
        "primary_category": "Bodily-Kinesthetic",
        "weights": {"bodily-kinesthetic": 0.50, "logical-mathematical": 0.30, "visual-spatial": 0.20}
    },
    {
        "career": "Athlete",
        "primary_category": "Bodily-Kinesthetic",
        "weights": {"bodily-kinesthetic": 0.70, "visual-spatial": 0.15, "interpersonal": 0.15}
    },
    {
        "career": "Physical Therapist",
        "primary_category": "Bodily-Kinesthetic",
        "weights": {"bodily-kinesthetic": 0.45, "interpersonal": 0.35, "logical-mathematical": 0.20}
    },
    {
        "career": "Dancer",
        "primary_category": "Bodily-Kinesthetic",
        "weights": {"bodily-kinesthetic": 0.65, "musical": 0.20, "visual-spatial": 0.15}
    },
    {
        "career": "Fitness Trainer",
        "primary_category": "Bodily-Kinesthetic",
        "weights": {"bodily-kinesthetic": 0.55, "interpersonal": 0.30, "intrapersonal": 0.15}
    },

    # Verbal-Linguistic
    {
        "career": "Writer",
        "primary_category": "Verbal-Linguistic",
        "weights": {"verbal-linguistic": 0.60, "intrapersonal": 0.25, "interpersonal": 0.15}
    },
    {
        "career": "Journalist",
        "primary_category": "Verbal-Linguistic",
        "weights": {"verbal-linguistic": 0.55, "interpersonal": 0.30, "logical-mathematical": 0.15}
    },
    {
        "career": "Lawyer",
        "primary_category": "Verbal-Linguistic",
        "weights": {"verbal-linguistic": 0.55, "logical-mathematical": 0.25, "interpersonal": 0.20}
    },
    {
        "career": "Editor",
        "primary_category": "Verbal-Linguistic",
        "weights": {"verbal-linguistic": 0.60, "intrapersonal": 0.25, "logical-mathematical": 0.15}
    },
    {
        "career": "Translator",
        "primary_category": "Verbal-Linguistic",
        "weights": {"verbal-linguistic": 0.65, "interpersonal": 0.20, "intrapersonal": 0.15}
    },

    # Interpersonal
    {
        "career": "Teacher",
        "primary_category": "Interpersonal",
        "weights": {"interpersonal": 0.50, "verbal-linguistic": 0.30, "intrapersonal": 0.20}
    },
    {
        "career": "Counselor",
        "primary_category": "Interpersonal",
        "weights": {"interpersonal": 0.55, "intrapersonal": 0.30, "verbal-linguistic": 0.15}
    },
    {
        "career": "Manager",
        "primary_category": "Interpersonal",
        "weights": {"interpersonal": 0.50, "logical-mathematical": 0.30, "verbal-linguistic": 0.20}
    },
    {
        "career": "Public Relations Specialist",
        "primary_category": "Interpersonal",
        "weights": {"interpersonal": 0.55, "verbal-linguistic": 0.30, "visual-spatial": 0.15}
    },
    {
        "career": "Human Resources Specialist",
        "primary_category": "Interpersonal",
        "weights": {"interpersonal": 0.55, "verbal-linguistic": 0.25, "logical-mathematical": 0.20}
    },

    # Intrapersonal
    {
        "career": "Psychologist",
        "primary_category": "Intrapersonal",
        "weights": {"intrapersonal": 0.45, "interpersonal": 0.35, "verbal-linguistic": 0.20}
    },
    {
        "career": "Philosopher",
        "primary_category": "Intrapersonal",
        "weights": {"intrapersonal": 0.60, "verbal-linguistic": 0.25, "logical-mathematical": 0.15}
    },
    {
        "career": "Life Coach",
        "primary_category": "Intrapersonal",
        "weights": {"intrapersonal": 0.50, "interpersonal": 0.35, "verbal-linguistic": 0.15}
    },
    {
        "career": "Author",
        "primary_category": "Intrapersonal",
        "weights": {"intrapersonal": 0.55, "verbal-linguistic": 0.30, "logical-mathematical": 0.15}
    },
    {
        "career": "Research Scholar",
        "primary_category": "Intrapersonal",
        "weights": {"intrapersonal": 0.50, "logical-mathematical": 0.30, "verbal-linguistic": 0.20}
    },

    # Naturalist
    {
        "career": "Biologist",
        "primary_category": "Naturalist",
        "weights": {"naturalist": 0.55, "logical-mathematical": 0.30, "visual-spatial": 0.15}
    },
    {
        "career": "Environmentalist",
        "primary_category": "Naturalist",
        "weights": {"naturalist": 0.55, "interpersonal": 0.25, "logical-mathematical": 0.20}
    },
    {
        "career": "Veterinarian",
        "primary_category": "Naturalist",
        "weights": {"naturalist": 0.55, "bodily-kinesthetic": 0.25, "logical-mathematical": 0.20}
    },
    {
        "career": "Farmer",
        "primary_category": "Naturalist",
        "weights": {"naturalist": 0.60, "bodily-kinesthetic": 0.25, "logical-mathematical": 0.15}
    },
    {
        "career": "Wildlife Conservationist",
        "primary_category": "Naturalist",
        "weights": {"naturalist": 0.55, "interpersonal": 0.25, "bodily-kinesthetic": 0.20}
    },
    {
        "career": "Marine Biologist",
        "primary_category": "Naturalist",
        "weights": {"naturalist": 0.55, "logical-mathematical": 0.25, "visual-spatial": 0.20}
    },

    # Musical
    {
        "career": "Musician",
        "primary_category": "Musical",
        "weights": {"musical": 0.65, "intrapersonal": 0.20, "bodily-kinesthetic": 0.15}
    },
    {
        "career": "Sound Engineer",
        "primary_category": "Musical",
        "weights": {"musical": 0.45, "logical-mathematical": 0.40, "visual-spatial": 0.15}
    },
    {
        "career": "Composer",
        "primary_category": "Musical",
        "weights": {"musical": 0.65, "logical-mathematical": 0.20, "intrapersonal": 0.15}
    },
    {
        "career": "Singer",
        "primary_category": "Musical",
        "weights": {"musical": 0.65, "bodily-kinesthetic": 0.20, "interpersonal": 0.15}
    },
    {
        "career": "Music Producer",
        "primary_category": "Musical",
        "weights": {"musical": 0.50, "logical-mathematical": 0.30, "interpersonal": 0.20}
    }
]

career_map = {
    "musical": "Musician, Composer, Singer, Sound Engineer",
    "logical-mathematical": "Scientist, Engineer, Mathematician, Data Analyst",
    "logical_mathematical": "Scientist, Engineer, Mathematician, Data Analyst",
    "logical mathematical": "Scientist, Engineer, Mathematician, Data Analyst",
    "logical": "Scientist, Engineer, Mathematician, Data Analyst",
    "logical-math": "Scientist, Engineer, Mathematician, Data Analyst",
    "verbal-linguistic": "Writer, Journalist, Teacher, Lawyer",
    "verbal_linguistic": "Writer, Journalist, Teacher, Lawyer",
    "verbal linguistic": "Writer, Journalist, Teacher, Lawyer",
    "verbal": "Writer, Journalist, Teacher, Lawyer",
    "bodily-kinesthetic": "Athlete, Dancer, Physical Therapist, Surgeon",
    "bodily_kinesthetic": "Athlete, Dancer, Physical Therapist, Surgeon",
    "bodily kinesthetic": "Athlete, Dancer, Physical Therapist, Surgeon",
    "bodily": "Athlete, Dancer, Physical Therapist, Surgeon",
    "kinesthetic": "Athlete, Dancer, Physical Therapist, Surgeon",
    "visual-spatial": "Architect, Designer, Artist, Pilot",
    "visual_spatial": "Architect, Designer, Artist, Pilot",
    "visual spatial": "Architect, Designer, Artist, Pilot",
    "visual": "Architect, Designer, Artist, Pilot",
    "interpersonal": "Teacher, Counselor, Manager, Salesperson",
    "inter-personal": "Teacher, Counselor, Manager, Salesperson",
    "inter_personal": "Teacher, Counselor, Manager, Salesperson",
    "intrapersonal": "Psychologist, Philosopher, Writer",
    "intra-personal": "Psychologist, Philosopher, Writer",
    "intra_personal": "Psychologist, Philosopher, Writer",
    "naturalist": "Biologist, Environmentalist, Farmer, Veterinarian"
}

CATEGORY_DISPLAY_MAP = {
    "logical-mathematical": "Logical-Mathematical",
    "verbal-linguistic": "Verbal-Linguistic",
    "bodily-kinesthetic": "Bodily-Kinesthetic",
    "visual-spatial": "Visual-Spatial",
    "interpersonal": "Interpersonal",
    "intrapersonal": "Intrapersonal",
    "musical": "Musical",
    "naturalist": "Naturalist"
}

def format_category_display(cat: str) -> str:
    if not cat:
        return ""
    norm = norm_cat_key(cat)
    return CATEGORY_DISPLAY_MAP.get(norm, cat.replace("_", " ").title())

def get_recommended_career(category_name: str) -> str:
    if not category_name:
        return "Scientist, Engineer, Mathematician, Data Analyst"
    cat_clean = str(category_name).strip().lower()
    if cat_clean in career_map:
        return career_map[cat_clean]
    norm_hyphen = cat_clean.replace("_", "-").replace(" ", "-")
    if norm_hyphen in career_map:
        return career_map[norm_hyphen]
    norm_underscore = cat_clean.replace("-", "_").replace(" ", "_")
    if norm_underscore in career_map:
        return career_map[norm_underscore]

    if "logical" in cat_clean or "math" in cat_clean:
        return career_map["logical-mathematical"]
    if "verbal" in cat_clean or "linguistic" in cat_clean:
        return career_map["verbal-linguistic"]
    if "bodily" in cat_clean or "kinesthetic" in cat_clean:
        return career_map["bodily-kinesthetic"]
    if "visual" in cat_clean or "spatial" in cat_clean:
        return career_map["visual-spatial"]
    if "interpersonal" in cat_clean or "inter-personal" in cat_clean:
        return career_map["interpersonal"]
    if "intrapersonal" in cat_clean or "intra-personal" in cat_clean:
        return career_map["intrapersonal"]
    if "musical" in cat_clean or "music" in cat_clean:
        return career_map["musical"]
    if "naturalist" in cat_clean or "nature" in cat_clean:
        return career_map["naturalist"]

    return "Scientist, Engineer, Mathematician, Data Analyst"


def norm_cat_key(k: str) -> str:
    ck = str(k).strip().lower().replace("_", "-").replace(" ", "-")
    if "logical" in ck or "math" in ck:
        return "logical-mathematical"
    if "verbal" in ck or "linguistic" in ck:
        return "verbal-linguistic"
    if "bodily" in ck or "kinesthetic" in ck:
        return "bodily-kinesthetic"
    if "visual" in ck or "spatial" in ck:
        return "visual-spatial"
    if "interpersonal" in ck or "inter-personal" in ck:
        return "interpersonal"
    if "intrapersonal" in ck or "intra-personal" in ck:
        return "intrapersonal"
    if "musical" in ck or "music" in ck:
        return "musical"
    if "naturalist" in ck or "nature" in ck:
        return "naturalist"
    return ck


def resolve_top_categories(scores: dict = None, percentages: dict = None, existing_top_cat: str = None):
    """
    Resolves top categories, accurately detecting ties.
    Returns: (list_of_normalized_category_keys, display_string)
    e.g. (['bodily-kinesthetic', 'naturalist'], 'Bodily-Kinesthetic & Naturalist')
    """
    scores = scores or {}
    percentages = percentages or {}

    norm_scores = {}
    for k, v in scores.items():
        nk = norm_cat_key(k)
        try:
            val = float(v)
        except (ValueError, TypeError):
            val = 0.0
        norm_scores[nk] = max(norm_scores.get(nk, 0.0), val)

    norm_pcts = {}
    for k, v in percentages.items():
        nk = norm_cat_key(k)
        try:
            val = float(v)
        except (ValueError, TypeError):
            val = 0.0
        norm_pcts[nk] = max(norm_pcts.get(nk, 0.0), val)

    tied_keys = []
    # 1. Check scores for ties
    if norm_scores:
        max_score = max(norm_scores.values())
        if max_score > 0:
            tied_keys = [k for k, v in norm_scores.items() if abs(v - max_score) < 1e-5]

    # 2. If no tie in scores, check percentages
    if not tied_keys and norm_pcts:
        max_pct = max(norm_pcts.values())
        if max_pct > 0:
            tied_keys = [k for k, v in norm_pcts.items() if abs(v - max_pct) < 1e-5]

    # 3. If existing_top_cat has multiple tied categories (e.g. with '&'), preserve/include them
    if existing_top_cat and "&" in existing_top_cat:
        existing_parts = [norm_cat_key(p.strip()) for p in existing_top_cat.split("&") if p.strip()]
        for p in existing_parts:
            if p and p not in tied_keys:
                tied_keys.append(p)

    # 4. If existing_top_cat was single and scores/pcts had no positive values, fallback to it
    if not tied_keys and existing_top_cat:
        norm_single = norm_cat_key(existing_top_cat.strip())
        if norm_single:
            tied_keys = [norm_single]

    if not tied_keys:
        tied_keys = ["logical-mathematical"]

    display_parts = [format_category_display(k) for k in tied_keys]
    display_str = " & ".join(display_parts)
    return tied_keys, display_str


def get_top_5_careers_with_scores(scores: dict, percentages: dict = None, top_categories = None):
    """
    Returns top 5 career recommendations strictly belonging to the student's
    top category / tied top categories.
    """
    if not scores:
        scores = {"logical-mathematical": 100}
    if not percentages:
        percentages = normalize_percentages(scores) if scores else {"logical-mathematical": 100}

    norm_pcts = {}
    for k, v in percentages.items():
        norm_key = norm_cat_key(k)
        try:
            val = float(v)
        except (ValueError, TypeError):
            val = 0.0
        norm_pcts[norm_key] = max(norm_pcts.get(norm_key, 0.0), val)

    if top_categories:
        if isinstance(top_categories, str):
            target_cats = [norm_cat_key(p.strip()) for p in top_categories.split("&") if p.strip()]
        else:
            target_cats = [norm_cat_key(c) for c in top_categories if c]
    else:
        target_cats, _ = resolve_top_categories(scores, percentages)

    if not target_cats:
        target_cats = ["logical-mathematical"]

    top_cat_val = max(norm_pcts.values()) if norm_pcts else 100.0
    if top_cat_val <= 0:
        top_cat_val = 100.0

    category_career_scores = {cat: [] for cat in target_cats}
    fallback_career_scores = []

    for profile in CAREER_PROFILES:
        prof_cat_key = norm_cat_key(profile["primary_category"])
        raw_weighted_score = 0.0
        for domain, weight in profile["weights"].items():
            domain_pct = norm_pcts.get(domain, 0.0)
            raw_weighted_score += domain_pct * weight

        fit_ratio = raw_weighted_score / top_cat_val
        fit_pct = round(min(98.0, max(15.0, fit_ratio * 82.0 + (raw_weighted_score * 0.15))), 1)
        if isinstance(fit_pct, float) and fit_pct.is_integer():
            fit_pct = int(fit_pct)

        item = {
            "career": profile["career"],
            "category": profile["primary_category"],
            "confidence_score": fit_pct,
            "confidence_percentage": f"{fit_pct}%",
            "raw_weighted_score": raw_weighted_score
        }

        if prof_cat_key in category_career_scores:
            category_career_scores[prof_cat_key].append(item)
        else:
            fallback_career_scores.append(item)

    for cat in target_cats:
        category_career_scores[cat].sort(
            key=lambda x: (x["confidence_score"], x["raw_weighted_score"]),
            reverse=True
        )

    top_5_items = []
    seen = set()

    max_len = max((len(category_career_scores[cat]) for cat in target_cats), default=0)
    for idx in range(max_len):
        for cat in target_cats:
            cat_list = category_career_scores[cat]
            if idx < len(cat_list):
                cand = cat_list[idx]
                if cand["career"] not in seen:
                    seen.add(cand["career"])
                    top_5_items.append({
                        "career": cand["career"],
                        "category": cand["category"],
                        "confidence_score": cand["confidence_score"],
                        "confidence_percentage": cand["confidence_percentage"]
                    })
                    if len(top_5_items) == 5:
                        break
        if len(top_5_items) == 5:
            break

    if len(top_5_items) < 5:
        fallback_career_scores.sort(
            key=lambda x: (x["confidence_score"], x["raw_weighted_score"]),
            reverse=True
        )
        for cand in fallback_career_scores:
            if cand["career"] not in seen:
                seen.add(cand["career"])
                top_5_items.append({
                    "career": cand["career"],
                    "category": cand["category"],
                    "confidence_score": cand["confidence_score"],
                    "confidence_percentage": cand["confidence_percentage"]
                })
                if len(top_5_items) == 5:
                    break

    top_5_str = ", ".join([f"{item['career']} ({item['confidence_percentage']})" for item in top_5_items])
    career_suggestions = [
        f"{item['career']} ({item['category']}) ➔ {item['confidence_percentage']} Confidence"
        for item in top_5_items
    ]

    return top_5_items, top_5_str, career_suggestions


def generate_insights_and_suggestions(scores: dict, percentages: dict = None, top_categories = None):
    if not scores:
        return [], [], [], ""
    top_5_items, top_5_str, career_suggestions = get_top_5_careers_with_scores(scores, percentages, top_categories=top_categories)

    sorted_cats = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    top_3 = sorted_cats[:3]
    insights = [
        f"{cat}: Strong inclination towards {cat.lower()} intelligence."
        for cat, _ in top_3
    ]
    return insights, career_suggestions, top_5_items, top_5_str


import base64
from io import BytesIO
from datetime import datetime, timezone
import math
from fastapi import HTTPException
def normalize_percentages(scores: dict) -> dict:
    total = sum(scores.values())

    # If total is 0 → return all zeros
    if total == 0:
        return {k: 0 for k in scores}

    # 1️⃣ Exact percentages
    exact = {k: (v / total) * 100 for k, v in scores.items()}

    # 2️⃣ Floor values
    floor_pct = {k: math.floor(p) for k, p in exact.items()}

    # 3️⃣ Remaining percentage points to distribute
    remaining = 100 - sum(floor_pct.values())

    # 4️⃣ Sort categories by fractional remainder descending
    remainders = [(k, exact[k] - floor_pct[k], scores[k]) for k in scores]
    remainders.sort(key=lambda x: (-x[1], -x[2]))

    # 5️⃣ Distribute remaining points
    result = floor_pct.copy()
    for i in range(remaining):
        key = remainders[i][0]
        result[key] += 1

    return result



@router.post("/analyze-career/{student_id}")

async def analyze_career(
    student_id: str,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user)
):
    """Automatically analyze the latest completed attempt for a student"""

    # 1️⃣ Fetch student answers
    student_doc = await db.answers.find_one({"student_id": ObjectId(student_id)})
    if not student_doc:
        raise HTTPException(status_code=404, detail="No answers found")

    attempts = student_doc.get("attempts", [])
    completed_attempts = [a for a in attempts if a.get("status") == "completed"]

    if not completed_attempts:
        raise HTTPException(
            status_code=400,
            detail="No completed attempt found"
        )

    latest_attempt = max(completed_attempts, key=lambda a: a["attempt"])
    attempt_num = latest_attempt["attempt"]

    # 2️⃣ Scores & Tie Handling
    categories = latest_attempt.get("categories", [])
    scores = {c["category"]: c.get("total_marks", 0) for c in categories}
    percentages = normalize_percentages(scores)

    tied_top_cats, top_cat = resolve_top_categories(scores, percentages)
    top_5_items, top_5_str, career_suggestions = get_top_5_careers_with_scores(scores, percentages, top_categories=tied_top_cats)
    recommended_career = top_5_str
    sorted_cats = sorted(scores.items(), key=lambda x: x[1], reverse=True)

    top_3 = sorted_cats[:3]
    insights = [
        f"{cat}: Strong inclination towards {cat.lower()} intelligence."
        for cat, _ in top_3
    ]

    # 3️⃣ Save career analysis
    await db.career_analyzer.update_one(
        {"student_id": student_id, "attempt": attempt_num},
        {
            "$set": {
                "scores": scores,
                "overall_score": sum(scores.values()),
                "percentages": percentages,
                "top_category": top_cat,
                "recommended_career": recommended_career,
                "top_5_careers": top_5_items,
                "personality_insights": insights,
                "career_suggestions": career_suggestions,
                "timestamp": get_ist_now()
            }
        },
        upsert=True
    )

    # 4️⃣ Fetch student class & Trigger Future study
    try:
        s_oid = ObjectId(student_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid student_id format")

    student = await db.students.find_one({"_id": s_oid})
    student_class = student.get("student_class") if student else None

    if student_class:
        background_tasks.add_task(
            generate_and_store_future_study,
            db,
            student_id,
            student_class,
            recommended_career,
            top_cat
        )

    # 6️⃣ Immediate response
    return {
        "status_code": 200,
        "student_id": student_id,
        "analyzed_attempt": attempt_num,
        "scores": scores,
        "overall_score": sum(scores.values()),
        "percentages": percentages,
        "top_category": top_cat,
        "recommended_career": recommended_career,
        "personality_insights": insights,
        "career_suggestions": career_suggestions,
        "future_study_status": "processing"
    }



@router.get(
    "/future-study/{student_id}",
    summary="Get Future Study",
    description="Generate Future Study Guidance"
)
async def get_future_study(
    student_id: str,
    current=Depends(admin_or_user)
):
    record = await db.future_study.find_one(
        {"student_id": student_id},
        sort=[("created_at", -1)]
    )

    # Check if record has old fabricated YouTube URLs or is missing
    has_fake_links = False
    if record:
        resources = record.get("resources") or {}
        videos = resources.get("youtube_videos") or []
        for v in videos:
            link = v.get("link", "")
            if "watch?v=" in link or "youtu.be" in link:
                has_fake_links = True
                break

    if not record or has_fake_links:
        s_oid = None
        try:
            s_oid = ObjectId(student_id)
        except Exception:
            pass

        student = await db.students.find_one(
            {"$or": [{"student_id": student_id}, {"_id": s_oid}]} if s_oid else {"student_id": student_id}
        )
        student_class = (student.get("student_class") if student else None) or (record.get("student_class") if record else None)

        career_rec = await db.career_analyzer.find_one(
            {"student_id": {"$in": [student_id, str(s_oid), s_oid] if s_oid else [student_id]}},
            sort=[("timestamp", -1)]
        )

        if career_rec and student_class:
            scores = career_rec.get("scores", {})
            percentages = career_rec.get("percentages", {})
            resolved_cats, top_cat = resolve_top_categories(scores, percentages, career_rec.get("top_category"))
            top_5_items, top_5_str, _ = get_top_5_careers_with_scores(scores, percentages, top_categories=resolved_cats)
            rec_career = top_5_str or career_rec.get("recommended_career") or get_recommended_career(top_cat)

            clean_resources = await generate_and_store_future_study(
                db, student_id, str(student_class), rec_career, top_cat
            )
            return {
                "status_code": 200,
                "student_id": student_id,
                "recommended_career": rec_career,
                "top_category": top_cat,
                "student_class": str(student_class),
                "future_study": clean_resources,
                "created_at": to_ist_iso(get_ist_now())
            }

    if not record:
        raise HTTPException(
            status_code=200,
            detail="Future study guidance not generated yet"
        )

    return {
        "status_code": 200,
        "student_id": student_id,
        "recommended_career": record.get("recommended_career"),
        "top_category": record.get("top_category"),
        "student_class": record.get("student_class"),
        "future_study": record.get("resources"),
        "created_at": to_ist_iso(record.get("created_at") or get_ist_now())
    }

 




@router.get("/career-analysis/{student_id}/{attempt}")
async def get_career_analysis(student_id: str, attempt: int,
    current=Depends(admin_or_user)
):
    """
    Fetch career analysis for a specific student and attempt number.
    """

    try:
        s_oid = ObjectId(student_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid student_id format")
    record = await db.career_analyzer.find_one(
        {"student_id": str(s_oid), "attempt": attempt},
        {"_id": 0}   # hide MongoDB ObjectId
    )
    record = serialize_mongo_doc(record)  
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"No career analysis found for student {student_id} in attempt {attempt}"
        )
    record = serialize_mongo_doc(record)

    scores = record.get("scores", {})
    percentages = record.get("percentages", {})
    resolved_cats, top_cat_str = resolve_top_categories(scores, percentages, record.get("top_category"))
    top_5_items, top_5_str, career_suggestions = get_top_5_careers_with_scores(scores, percentages, top_categories=resolved_cats)
    record["top_category"] = top_cat_str
    record["recommended_career"] = top_5_str
    record["top_5_careers"] = top_5_items
    record["career_suggestions"] = career_suggestions
    if not record.get("personality_insights"):
        gen_insights, _, _, _ = generate_insights_and_suggestions(scores, percentages, top_categories=resolved_cats)
        record["personality_insights"] = gen_insights

    return {
        "status_code": 200,
        "student_id": student_id,
        "attempt": attempt,
        "career_analysis": record
    }


@router.get("/career-history/{student_id}")
async def get_career_history(student_id: str,
    current=Depends(admin_or_user)
):

    try:
        s_oid = ObjectId(student_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid student_id format")

    # Get all career analysis attempts
    career_records = await db.career_analyzer.find({"student_id": str(s_oid)}).sort("timestamp", -1).to_list(None)
    if not career_records:
        raise HTTPException(status_code=200, detail="No career analysis found for this student")

    # Get student's answer document
    answers_doc = await db.answers.find_one({"student_id": s_oid})

    if not answers_doc:
        raise HTTPException(status_code=200, detail="No answers found for this student")

    # Build detailed data per attempt
    full_attempts = []
    for attempt in answers_doc.get("attempts", []):
        categories_detailed = []

        for cat in attempt.get("categories", []):
            answers_detailed = []
            cat_recalculated_marks = 0
            cat_rating_values = []

            for ans in cat.get("answers", []):
                qid = ans.get("question_id")
                student_answer = ans.get("answer_value")

                try:
                    q_oid = ObjectId(qid)
                except Exception:
                    q_oid = None

                # Fetch question details
                question = await db.questions.find_one(
                    {"_id": q_oid},
                    {"text": 1, "type": 1, "options": 1, "image_options": 1,
                     "question_image": 1, "correct_index": 1, "correct_answer": 1}
                ) if q_oid else None

                if not question:
                    # Provide fallback if question was deleted
                    answers_detailed.append({
                        "question_id": qid,
                        "question_text": "[Deleted Question]",
                        "options": [],
                        "student_answer": student_answer,
                        "type": "deleted",
                        "correct_index": None,
                        "correct_answer": None,
                        "is_correct": False
                    })
                    continue

                eval_result = evaluate_question_answer(question, student_answer)
                is_correct = eval_result["is_correct"]
                verified_ci = eval_result["verified_correct_index"]
                verified_ca = eval_result["verified_correct_answer"]
                q_type = eval_result["q_type"]
                options = eval_result["options"]

                if q_type == "rating":
                    try:
                        cat_rating_values.append(float(student_answer))
                    except (ValueError, TypeError):
                        pass
                elif is_correct:
                    cat_recalculated_marks += 1

                # Append detailed answer
                answer_item = {
                    "question_id": qid,
                    "question_text": question.get("text"),
                    "options": options,
                    "student_answer": student_answer,
                    "type": q_type,
                    "correct_index": verified_ci,
                    "correct_answer": verified_ca,
                    "is_correct": is_correct
                }
                if q_type == "image":
                    raw_image = question.get("question_image") or question.get("image") if question else None
                    if isinstance(raw_image, str):
                        cleaned_image = raw_image.strip()
                        q_img = cleaned_image if (cleaned_image and cleaned_image.lower() != "null") else None
                    else:
                        q_img = None
                    answer_item["question_image"] = q_img

                answers_detailed.append(answer_item)

            if cat_rating_values:
                cat_recalculated_marks += sum(cat_rating_values) / len(cat_rating_values)

            # Dynamically recalculate marks to prevent returning stale or inflated marks
            cat_total = cat_recalculated_marks if cat.get("answers") else cat.get("total_marks", 0)

            # Append category-level details
            categories_detailed.append({
                "category": cat["category"],
                "total_marks": cat_total,
                "answers": answers_detailed
            })

        # Append attempt-level details
        full_attempts.append({
            "attempt": attempt["attempt"],
            "timestamp_utc": attempt["timestamp_utc"],
            "status": attempt.get("status", "in-progress"),
            "categories": categories_detailed
        })

    # Merge attempts with career analysis results
    combined_history = []
    for record in career_records:
        attempt_no = record.get("attempt", 0)

        matching_attempt = next((a for a in full_attempts if a["attempt"] == attempt_no), None)
        scores = record.get("scores", {})
        percentages = record.get("percentages", {})
        if matching_attempt and (not scores or len(scores) < len(matching_attempt.get("categories", []))):
            scores = {c["category"]: c.get("total_marks", 0) for c in matching_attempt.get("categories", [])}
            percentages = normalize_percentages(scores)

        resolved_cats, top_cat_str = resolve_top_categories(scores, percentages, record.get("top_category"))
        top_5_items, top_5_str, career_suggestions = get_top_5_careers_with_scores(scores, percentages, top_categories=resolved_cats)
        insights = record.get("personality_insights")
        if not insights:
            insights, _, _, _ = generate_insights_and_suggestions(scores, percentages, top_categories=resolved_cats)

        combined_history.append({
            "attempt": attempt_no,
            "timestamp": to_ist_iso(record.get("timestamp")),
            "top_category": top_cat_str,
            "recommended_career": top_5_str,
            "top_5_careers": top_5_items,
            "personality_insights": insights,
            "career_suggestions": career_suggestions,
            "scores": scores,
            "percentages": percentages,
            "answers_detail": matching_attempt
        })

    return {
        "student_id": student_id,
        "total_attempts": len(combined_history),
        "career_history": combined_history
    }




# --------------------- New User Status Update -------------------------

@router.post("/update-user-status/{student_id}")
async def update_user_status(
    student_id: str,
    current_user: dict = Depends(get_current_user)
):
    """
    Sets is_new_user to False for a specific student.
    Called when the student first opens their dashboard.
    """

    # 🔐 Optional: Authorization check
    user_student_id = current_user.get("student_id")
    if user_student_id and user_student_id != student_id:
        raise HTTPException(status_code=403, detail="Unauthorized access")

    # ✅ Validate ObjectId
    try:
        s_oid = ObjectId(student_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid student_id format")

    # ✅ Update student
    result = await db.students.update_one(
        {"_id": s_oid},
        {"$set": {"is_new_user": False}}
    )

    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Student not found")

    return {
        "status_code": 200,
        "message": "User status updated to 'not new'",
        "student_id": student_id,
        "is_new_user": False
    }

