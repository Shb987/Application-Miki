from fastapi import HTTPException
from app.core.database import db
from bson import ObjectId
from datetime import datetime, timezone
from pymongo import ReturnDocument

FEATURE_MAP = {
    "exam": "exam_balance",
    "voice": "voice_balance_mins",
    "tutor": "tutor_balance_qs",
    "class": "class_balance"
}


async def _prepare_student_bucket(student_id: str, feature: str, cost: int):
    """Validate IDs, ensure student/bucket defaults exist, and apply Basic daily reset if due."""
    if feature not in FEATURE_MAP:
        raise ValueError(f"Unknown feature: {feature}")
    if cost <= 0:
        raise HTTPException(status_code=400, detail="Quota cost must be positive")

    bucket_key = FEATURE_MAP[feature]
    try:
        s_oid = ObjectId(student_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid student_id format")

    student = await db.students.find_one({"_id": s_oid})
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    if "subscription" not in student:
        student["subscription"] = {"current_tier": "basic", "last_recharge_date": None}

    if "usage_buckets" not in student:
        default_buckets = {
            "exam_balance": 1,
            "voice_balance_mins": 2,
            "tutor_balance_qs": 5,
            "class_balance": 2
        }
        student["usage_buckets"] = default_buckets
        await db.students.update_one(
            {"_id": s_oid},
            {"$set": {"subscription": student["subscription"], "usage_buckets": default_buckets}}
        )

    tier = student["subscription"].get("current_tier", "basic")
    buckets = student["usage_buckets"]

    if tier == "basic" and feature == "tutor":
        last_reset = student["subscription"].get("last_tutor_reset_date")
        today = datetime.now(timezone.utc).date()

        needs_reset = False
        if not last_reset:
            needs_reset = True
        else:
            if isinstance(last_reset, str):
                try:
                    last_reset_dt = datetime.fromisoformat(last_reset.replace('Z', '+00:00'))
                except Exception:
                    last_reset_dt = None
            else:
                last_reset_dt = last_reset

            if not last_reset_dt or last_reset_dt.date() < today:
                needs_reset = True

        if needs_reset:
            basic_plan = await db.subscription_plans.find_one({"_id": "basic"})
            daily_limit = basic_plan.get("buckets", {}).get("tutor_balance_qs", 15) if basic_plan else 15
            buckets["tutor_balance_qs"] = daily_limit
            await db.students.update_one(
                {"_id": s_oid},
                {"$set": {
                    "usage_buckets.tutor_balance_qs": daily_limit,
                    "subscription.last_tutor_reset_date": datetime.now(timezone.utc)
                }}
            )

        current_balance = buckets.get(bucket_key, 0)
        if current_balance < cost and not student.get("subscription", {}).get("quota_upgraded_v2"):
            basic_plan = await db.subscription_plans.find_one({"_id": "basic"})
            daily_limit = basic_plan.get("buckets", {}).get("tutor_balance_qs", 15) if basic_plan else 15
            buckets["tutor_balance_qs"] = daily_limit
            await db.students.update_one(
                {"_id": s_oid},
                {"$set": {
                    "usage_buckets.tutor_balance_qs": daily_limit,
                    "subscription.quota_upgraded_v2": True,
                    "subscription.last_tutor_reset_date": datetime.now(timezone.utc)
                }}
            )

    return s_oid, bucket_key


async def reserve_quota(student_id: str, feature: str, cost: int = 1) -> int:
    """
    Atomically reserve `cost` units from `usage_buckets.<bucket_key>`.
    Prevents concurrent race conditions via conditional `$gte` check in MongoDB.
    Returns the remaining balance after reservation, or raises HTTP 402 if insufficient.
    """
    s_oid, bucket_key = await _prepare_student_bucket(student_id, feature, cost)

    updated = await db.students.find_one_and_update(
        {
            "_id": s_oid,
            f"usage_buckets.{bucket_key}": {"$gte": cost}
        },
        {
            "$inc": {f"usage_buckets.{bucket_key}": -cost}
        },
        return_document=ReturnDocument.AFTER
    )

    if not updated:
        raise HTTPException(
            status_code=402,
            detail=f"Insufficient quota for {feature}. Please recharge your account."
        )

    return int(updated.get("usage_buckets", {}).get(bucket_key, 0))


async def refund_quota(student_id: str, feature: str, cost: int = 1) -> bool:
    """Refund previously reserved quota units when processing fails before delivering a response."""
    if feature not in FEATURE_MAP or cost <= 0:
        return False
    bucket_key = FEATURE_MAP[feature]
    try:
        s_oid = ObjectId(student_id)
    except Exception:
        return False

    res = await db.students.update_one(
        {"_id": s_oid},
        {"$inc": {f"usage_buckets.{bucket_key}": cost}}
    )
    return bool(getattr(res, "matched_count", 0))


async def check_and_use_quota(student_id: str, feature: str, cost: int = 1):
    """
    Checks if a student has enough balance for a feature and atomically decrements it.
    If insufficient, raises HTTPException (402 Payment Required).
    """
    await reserve_quota(student_id, feature, cost=cost)
    return True

async def has_premium_access(student_id: str):
    """
    Checks if a student has Plus or Pro status.
    This is true if they have any paid balance > 0 and are on the right tier.
    """
    try:
        student = None
        if ObjectId.is_valid(student_id):
            student = await db.students.find_one({"_id": ObjectId(student_id)})
        if not student:
            student = await db.students.find_one({"student_id": student_id})
        if not student:
            return False
            
        tier = student.get("subscription", {}).get("current_tier", "basic")
        if tier in ["plus", "pro"]:
            buckets = student.get("usage_buckets", {})
            # Check if they have ANY balance
            if (buckets.get("exam_balance", 0) > 0 or 
                buckets.get("voice_balance_mins", 0) > 0 or 
                buckets.get("tutor_balance_qs", 0) > 0 or
                buckets.get("class_balance", 0) > 0):
                return True
                
            # If all balances are 0, they revert to basic
            await db.students.update_one(
                {"_id": student["_id"]},
                {"$set": {"subscription.current_tier": "basic"}}
            )
            return False
            
        return False
    except Exception as e:
        print(f"Error in has_premium_access: {e}")
        return False
