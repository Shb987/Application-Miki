from fastapi import APIRouter, HTTPException, Depends
from bson import ObjectId
from app.core.database import db
from app.models.social_models import ContributorCreate, ContributorInDB
from app.utils.admin_auth import get_password_hash, require_permission
router = APIRouter()

@router.post("/contributors/register", response_model=ContributorInDB)
async def register_contributor(contributor: ContributorCreate, current_admin: dict = Depends(require_permission("Social Content & Contributors", "create"))):
    # Check if username exists
    existing = await db.contributors.find_one({"username": contributor.username})
    if existing:
        raise HTTPException(status_code=400, detail="Username already registered")
    
    contributor_db = ContributorInDB(
        **contributor.model_dump(exclude={"password"}),
        password=get_password_hash(contributor.password)
    )
    
    # We let Mongo handle the _id generation
    contributor_dict = contributor_db.model_dump()
    
    result = await db.contributors.insert_one(contributor_dict)
    contributor_dict["_id"] = str(result.inserted_id)
    return contributor_dict

@router.get("/contributors")
async def list_contributors(current_admin: dict = Depends(require_permission("Social Content & Contributors", "read"))):
    cursor = db.contributors.find()
    contributors = await cursor.to_list(length=100)

    post_counts_pipeline = [
        {"$match": {"contributor_id": {"$ne": None}}},
        {"$group": {"_id": {"$toString": "$contributor_id"}, "count": {"$sum": 1}}},
    ]
    count_docs = await db.social_content.aggregate(post_counts_pipeline).to_list(length=None)
    post_count_map = {str(d["_id"]): int(d.get("count", 0)) for d in count_docs}

    # Ensure _id is present and attach posts_count
    for c in contributors:
        if "_id" in c:
            c["_id"] = str(c["_id"])
        c["posts_count"] = post_count_map.get(c.get("_id", ""), 0)
    return contributors

@router.get("/content")
async def list_all_content(current_admin: dict = Depends(require_permission("Social Content & Contributors", "read"))):
    # We fetch content and join it with contributor info to show author name
    cursor = db.social_content.find().sort("created_at", -1)
    contents = await cursor.to_list(length=200)
    
    # Fetch contributor names handling both ObjectId and string _id formats
    raw_ids = list({str(c["contributor_id"]).strip() for c in contents if c.get("contributor_id")})
    id_candidates = []
    for cid in raw_ids:
        id_candidates.append(cid)
        if ObjectId.is_valid(cid):
            id_candidates.append(ObjectId(cid))

    contributors = (
        await db.contributors.find({"_id": {"$in": id_candidates}}).to_list(length=None)
        if id_candidates
        else []
    )
    contributor_map = {
        str(c["_id"]): (c.get("name") or c.get("username") or "Unknown")
        for c in contributors
    }
    
    for c in contents:
        if "_id" in c:
            c["_id"] = str(c["_id"])
        cid_str = str(c.get("contributor_id") or "").strip()
        c["contributor_name"] = contributor_map.get(cid_str, "Unknown")
        
    return contents


@router.delete("/contributors/{contributor_id}")
async def delete_contributor(
    contributor_id: str,
    current_admin: dict = Depends(require_permission("Social Content & Contributors", "delete")),
):
    """Delete a contributor and all social content posts created by them."""
    id_candidates = [contributor_id]
    if ObjectId.is_valid(contributor_id):
        id_candidates.append(ObjectId(contributor_id))

    contributor = await db.contributors.find_one({"_id": {"$in": id_candidates}})
    if not contributor:
        raise HTTPException(status_code=404, detail="Contributor not found")

    str_id = str(contributor["_id"])
    post_id_candidates = list({str_id, contributor_id})
    if ObjectId.is_valid(str_id):
        post_id_candidates.append(ObjectId(str_id))

    await db.contributors.delete_one({"_id": contributor["_id"]})
    del_posts_res = await db.social_content.delete_many({"contributor_id": {"$in": post_id_candidates}})

    return {
        "status": "success",
        "message": "Contributor and their posts deleted successfully",
        "contributor_id": str_id,
        "deleted_posts_count": del_posts_res.deleted_count,
    }
