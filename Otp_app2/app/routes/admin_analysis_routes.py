from fastapi import APIRouter, Depends, HTTPException
from typing import Dict, Any
from datetime import datetime, timedelta, timezone
from app.core.database import db
from app.utils.admin_auth import require_permission

router = APIRouter(prefix="/ai-stats", tags=["Admin AI Analytics"])

_ADMIN_IDS = ["ADMIN", "SYSTEM", "", None]


@router.get("/summary", response_model=Dict[str, Any])
async def get_ai_usage_summary(
    days: int = 30,
    scope: str = "all",
    current_admin: dict = Depends(require_permission("Analytics", "read")),
):
    """
    Returns an aggregated summary of AI usage and costs over the last `days` days,
    including separate Admin and Student LLM usage breakdowns.
    """
    try:
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        base_match: Dict[str, Any] = {"timestamp": {"$gte": cutoff_date}}

        scope_clean = (scope or "all").strip().lower()
        if scope_clean == "admin":
            base_match["student_id"] = {"$in": _ADMIN_IDS}
        elif scope_clean == "student":
            base_match["student_id"] = {"$nin": _ADMIN_IDS}

        # Aggregation Pipeline for Total Usage (filtered by scope)
        pipeline = [
            {"$match": base_match},
            {"$group": {
                "_id": None,
                "total_tokens": {"$sum": "$total_tokens"},
                "total_cost_usd": {"$sum": "$estimated_cost_usd"},
                "total_calls": {"$sum": 1}
            }}
        ]
        summary_result = await db.ai_usage_logs.aggregate(pipeline).to_list(1)

        # Admin vs Student split (always over the date window)
        split_pipeline = [
            {"$match": {"timestamp": {"$gte": cutoff_date}}},
            {"$group": {
                "_id": {
                    "$cond": [
                        {"$in": ["$student_id", _ADMIN_IDS]},
                        "admin",
                        "student"
                    ]
                },
                "total_tokens": {"$sum": "$total_tokens"},
                "total_cost_usd": {"$sum": "$estimated_cost_usd"},
                "total_calls": {"$sum": 1}
            }}
        ]
        split_results = await db.ai_usage_logs.aggregate(split_pipeline).to_list(10)
        split_map = {
            r["_id"]: {
                "total_tokens": r.get("total_tokens", 0),
                "total_calls": r.get("total_calls", 0),
                "total_cost_usd": round(float(r.get("total_cost_usd") or 0.0), 4),
            }
            for r in split_results
        }
        admin_usage = split_map.get("admin", {"total_tokens": 0, "total_calls": 0, "total_cost_usd": 0.0})
        student_usage = split_map.get("student", {"total_tokens": 0, "total_calls": 0, "total_cost_usd": 0.0})

        # Aggregation Pipeline for Module Breakdown (Bar Chart)
        module_pipeline = [
            {"$match": base_match},
            {"$group": {
                "_id": "$action_type",
                "cost": {"$sum": "$estimated_cost_usd"}
            }},
            {"$sort": {"cost": -1}}
        ]
        module_results = await db.ai_usage_logs.aggregate(module_pipeline).to_list(100)
        
        # Aggregation Pipeline for Model Usage (Doughnut Chart)
        model_pipeline = [
            {"$match": base_match},
            {"$group": {
                "_id": "$model_used",
                "tokens": {"$sum": "$total_tokens"}
            }},
            {"$sort": {"tokens": -1}}
        ]
        model_results = await db.ai_usage_logs.aggregate(model_pipeline).to_list(100)
        
        summary = summary_result[0] if summary_result else {"total_tokens": 0, "total_cost_usd": 0.0, "total_calls": 0}
        
        module_labels = [m["_id"] or "Other" for m in module_results]
        module_costs = [round(float(m["cost"] or 0.0), 4) for m in module_results]
        
        model_labels = [m["_id"] or "Other" for m in model_results]
        model_tokens = [m["tokens"] for m in model_results]
        
        return {
            "status": "success",
            "data": {
                "scope": scope_clean,
                "total_tokens": summary.get("total_tokens", 0),
                "total_calls": summary.get("total_calls", 0),
                "total_cost_usd": round(float(summary.get("total_cost_usd") or 0.0), 4),
                "admin_usage": admin_usage,
                "student_usage": student_usage,
                "module_costs": {
                    "labels": module_labels,
                    "costs": module_costs
                },
                "model_tokens": {
                    "labels": model_labels,
                    "tokens": model_tokens
                }
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
