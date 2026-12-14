import asyncio
import logging
from typing import Any, Dict, Optional
from bson import ObjectId
import httpx
from app.core.settings import settings

logger = logging.getLogger(__name__)

_EDUSOFT_REG_SOURCES = {"edusoft", "external_api", "external_api_existing", "edusoft_api"}


async def sync_student_update_to_edusoft(
    db,
    student_id: Any,
    updated_fields: Optional[Dict[str, Any]] = None,
) -> bool:
    """
    Push student profile updates from MIKI to EduSoft ONLY if the student
    is registered in EduSoft (has an edusoft_credentials record or EduSoft registration source).
    Non-EduSoft MIKI students are skipped without any network call.
    """
    try:
        sid_str = str(student_id)
        try:
            s_oid = ObjectId(sid_str)
            id_candidates = [sid_str, s_oid]
        except Exception:
            s_oid = None
            id_candidates = [sid_str]

        student = await db.students.find_one({"_id": {"$in": id_candidates}})
        if not student:
            return False

        cred = await db.edusoft_credentials.find_one({"student_id": {"$in": id_candidates}})
        reg_via = str(student.get("registered_via") or "").strip().lower()
        is_edusoft_student = bool(cred) or (reg_via in _EDUSOFT_REG_SOURCES)

        if not is_edusoft_student:
            return False

        # Determine target EduSoft update URL
        from urllib.parse import urlparse

        sync_url = (settings.EDUSOFT_SYNC_URL or "").strip()
        if sync_url:
            parsed = urlparse(sync_url)
            if parsed.scheme and parsed.netloc and parsed.path in ("", "/"):
                sync_url = f"{parsed.scheme}://{parsed.netloc}/api/miki/update-student"
        else:
            school_link = (
                (cred.get("school_link") if cred else None)
                or student.get("school_link")
                or settings.EDUSOFT_DEFAULT_SCHOOL_LINK
                or ""
            ).strip()
            if not school_link:
                logger.info(f"[EduSoft Sync] Skipped for student {sid_str}: no EDUSOFT_SYNC_URL or school_link.")
                return False
            parsed = urlparse(school_link)
            if parsed.scheme and parsed.netloc:
                sync_url = f"{parsed.scheme}://{parsed.netloc}/api/miki/update-student"
            else:
                sync_url = school_link.rstrip("/") + "/api/miki/update-student"

        # Keep local edusoft_credentials metadata in sync as well
        if cred and updated_fields:
            cred_patch: Dict[str, Any] = {}
            for key in ("student_name", "student_class", "division", "admission_no"):
                if updated_fields.get(key) is not None:
                    cred_patch[key] = updated_fields[key]
            if cred_patch:
                await db.edusoft_credentials.update_one({"_id": cred["_id"]}, {"$set": cred_patch})

        # Build outbound payload with MIKI + EduSoft identifiers and updated fields
        g_name = student.get("guardian_name") or student.get("parent_name") or student.get("father_name")
        g_phone = student.get("guardian_phone") or student.get("parent_mobile") or student.get("parent_phone")
        payload: Dict[str, Any] = {
            "student_id": sid_str,
            "edusoft_student_id": student.get("edusoft_student_id"),
            "username": cred.get("username") if cred else None,
            "admission_no": student.get("admission_no") or (cred.get("admission_no") if cred else None),
            "student_name": student.get("student_name"),
            "student_class": student.get("student_class"),
            "division": student.get("division"),
            "dob": student.get("dob"),
            "age": student.get("age"),
            "address": student.get("address"),
            "guardian_name": g_name,
            "parent_name": g_name,
            "father_name": g_name,
            "guardian_phone": g_phone,
            "parent_phone": g_phone,
            "father_phone": g_phone,
            "student_phone": student.get("student_phone") or student.get("mobile_number"),
            "syllabus": student.get("syllabus") or student.get("category"),
            "category": student.get("category") or student.get("syllabus"),
            "email": student.get("email"),
            "gender": student.get("gender"),
            "roll_no": student.get("roll_no"),
        }
        if updated_fields:
            payload["updated_fields"] = [k for k in updated_fields.keys() if k != "updated_at"]

        # Remove None values for cleaner payload
        clean_payload = {k: v for k, v in payload.items() if v is not None}

        headers = {
            "Content-Type": "application/json",
            "X-API-Key": settings.EDUSOFT_API_KEY,
        }

        async with httpx.AsyncClient(timeout=5.0) as http_client:
            resp = await http_client.post(sync_url, json=clean_payload, headers=headers)
            if 200 <= resp.status_code < 300:
                logger.info(f"[EduSoft Sync] Synced student {sid_str} -> {sync_url} ({resp.status_code})")
                return True
            logger.warning(
                f"[EduSoft Sync] Target {sync_url} returned {resp.status_code} for student {sid_str}: {resp.text[:200]}"
            )
            return False
    except Exception as e:
        logger.warning(f"[EduSoft Sync] Failed syncing student {student_id}: {e}")
        return False


def schedule_edusoft_student_sync(
    db,
    student_id: Any,
    updated_fields: Optional[Dict[str, Any]] = None,
) -> None:
    """Fire-and-forget background task to sync MIKI student updates to EduSoft."""
    try:
        asyncio.create_task(sync_student_update_to_edusoft(db, student_id, updated_fields))
    except Exception as e:
        logger.warning(f"[EduSoft Sync] Could not schedule sync task: {e}")
