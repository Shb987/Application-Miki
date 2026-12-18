from fastapi import APIRouter, Depends, HTTPException
from typing import Dict, Any
from datetime import datetime, timedelta, timezone
from app.core.database import db
from app.utils.admin_auth import require_permission

router = APIRouter(prefix="/ai-stats", tags=["Admin AI Analytics"])

_ADMIN_IDS = ["ADMIN", "SYSTEM", "", None]


_IST = timezone(timedelta(hours=5, minutes=30))


async def fetch_usage_trends_and_model_costs(
    filter_match: Dict[str, Any],
    days: int = 30,
    granularity: str = "daily",
) -> Dict[str, Any]:
    """
    Aggregates time-series AI usage trends (daily or monthly) and cost distribution by AI model.
    """
    granularity_clean = "monthly" if (granularity or "").strip().lower() == "monthly" else "daily"
    now_utc = datetime.now(timezone.utc)
    now_ist = datetime.now(_IST)

    # Cost distribution by AI model (uses the summary window)
    summary_cutoff = now_utc - timedelta(days=days)
    model_match = {**filter_match, "timestamp": {"$gte": summary_cutoff}}
    model_cost_pipeline = [
        {"$match": model_match},
        {"$group": {"_id": "$model_used", "cost": {"$sum": "$estimated_cost_usd"}}},
        {"$sort": {"cost": -1}},
    ]
    model_cost_results = await db.ai_usage_logs.aggregate(model_cost_pipeline).to_list(100)
    model_costs = {
        "labels": [m["_id"] or "Other" for m in model_cost_results],
        "costs": [round(float(m.get("cost") or 0.0), 4) for m in model_cost_results],
    }

    # Usage trends over time (daily = last `days` days, monthly = last 12 months)
    if granularity_clean == "monthly":
        trend_cutoff = now_utc - timedelta(days=365)
        date_fmt = "%Y-%m"
    else:
        trend_cutoff = now_utc - timedelta(days=days)
        date_fmt = "%Y-%m-%d"

    trend_match = {**filter_match, "timestamp": {"$gte": trend_cutoff}}
    trend_pipeline = [
        {"$match": trend_match},
        {
            "$group": {
                "_id": {
                    "$dateToString": {
                        "format": date_fmt,
                        "date": "$timestamp",
                        "timezone": "+05:30",
                    }
                },
                "calls": {"$sum": 1},
                "tokens": {"$sum": "$total_tokens"},
                "cost": {"$sum": "$estimated_cost_usd"},
            }
        },
        {"$sort": {"_id": 1}},
    ]
    trend_results = await db.ai_usage_logs.aggregate(trend_pipeline).to_list(400)
    trend_map = {r["_id"]: r for r in trend_results if r.get("_id")}

    labels, calls_series, tokens_series, costs_series = [], [], [], []
    if granularity_clean == "monthly":
        year, month = now_ist.year, now_ist.month
        month_keys = []
        for _ in range(12):
            month_keys.append((year, month))
            month -= 1
            if month == 0:
                month = 12
                year -= 1
        month_keys.reverse()
        for y, m in month_keys:
            key = f"{y:04d}-{m:02d}"
            labels.append(datetime(y, m, 1).strftime("%b %Y"))
            row = trend_map.get(key, {})
            calls_series.append(int(row.get("calls", 0) or 0))
            tokens_series.append(int(row.get("tokens", 0) or 0))
            costs_series.append(round(float(row.get("cost", 0.0) or 0.0), 4))
    else:
        num_days = max(1, min(90, days))
        start_date = (now_ist - timedelta(days=num_days - 1)).date()
        for offset in range(num_days):
            d = start_date + timedelta(days=offset)
            key = d.strftime("%Y-%m-%d")
            labels.append(d.strftime("%d %b"))
            row = trend_map.get(key, {})
            calls_series.append(int(row.get("calls", 0) or 0))
            tokens_series.append(int(row.get("tokens", 0) or 0))
            costs_series.append(round(float(row.get("cost", 0.0) or 0.0), 4))

    return {
        "model_costs": model_costs,
        "usage_trends": {
            "granularity": granularity_clean,
            "labels": labels,
            "calls": calls_series,
            "tokens": tokens_series,
            "costs": costs_series,
        },
    }


@router.get("/summary", response_model=Dict[str, Any])
async def get_ai_usage_summary(
    days: int = 30,
    scope: str = "all",
    granularity: str = "daily",
    current_admin: dict = Depends(require_permission("Analytics", "read")),
):
    """
    Returns an aggregated summary of AI usage and costs over the last `days` days,
    including separate Admin and Student LLM usage breakdowns.
    """
    try:
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=days)
        scope_filter: Dict[str, Any] = {}

        scope_clean = (scope or "all").strip().lower()
        if scope_clean == "admin":
            scope_filter["student_id"] = {"$in": _ADMIN_IDS}
        elif scope_clean == "student":
            scope_filter["student_id"] = {"$nin": _ADMIN_IDS}

        base_match: Dict[str, Any] = {"timestamp": {"$gte": cutoff_date}, **scope_filter}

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

        extra_charts = await fetch_usage_trends_and_model_costs(scope_filter, days=days, granularity=granularity)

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
                },
                "model_costs": extra_charts["model_costs"],
                "usage_trends": extra_charts["usage_trends"],
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
