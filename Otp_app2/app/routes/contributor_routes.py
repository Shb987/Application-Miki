from fastapi import APIRouter, HTTPException, Depends, Request
import re
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from app.core.database import db
from app.models.social_models import SocialContentCreate, SocialContentInDB
from app.utils.admin_auth import verify_password
from bson import ObjectId
router = APIRouter()
templates = Jinja2Templates(directory="app/templates/contributor")

# --- UI ROUTES ---
@router.get("/login-page", response_class=HTMLResponse)
async def contributor_login_page(request: Request):
    return templates.TemplateResponse("login.html", {"request": request})

@router.get("/dashboard-page", response_class=HTMLResponse)
async def contributor_dashboard_page(request: Request):
    return templates.TemplateResponse("dashboard.html", {"request": request})

# --- API ROUTES ---
class ContributorLogin(BaseModel):

    username: str
    password: str

async def _find_contributor(contributor_id: str):
    if not contributor_id:
        return None
    queries = [{"_id": contributor_id}]
    if ObjectId.is_valid(contributor_id):
        queries.append({"_id": ObjectId(contributor_id)})
    return await db.contributors.find_one({"$or": queries})


def _contributor_id_filter(contributor_id: str):
    if ObjectId.is_valid(contributor_id):
        return {"$in": [contributor_id, ObjectId(contributor_id)]}
    return contributor_id


@router.post("/login")
async def login(credentials: ContributorLogin):
    contributor = await db.contributors.find_one({"username": credentials.username})
    if not contributor or not verify_password(credentials.password, contributor["password"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    
    # In a real app, generate a JWT token here.
    # For now, returning the _id to simulate session token.
    return {
        "message": "Login successful",
        "contributor_id": str(contributor["_id"]),
        "contributor_name": contributor.get("name") or contributor.get("username") or "Contributor",
    }

@router.post("/content", response_model=SocialContentInDB)
async def create_content(content: SocialContentCreate, contributor_id: str):
    # Verify contributor exists
    contributor = await _find_contributor(contributor_id)
    if not contributor:
        raise HTTPException(status_code=404, detail="Contributor not found")

    clean_title = (content.title or "").strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Post title is required")

    duplicate = await db.social_content.find_one({
        "title": {"$regex": f"^{re.escape(clean_title)}$", "$options": "i"}
    })
    if duplicate:
        raise HTTPException(
            status_code=409,
            detail="A post with this title already exists. Duplicate posts are not allowed."
        )
        
    content_data = content.model_dump()
    content_data["title"] = clean_title
    content_db = SocialContentInDB(
        **content_data,
        contributor_id=str(contributor["_id"])
    )
    
    content_dict = content_db.model_dump()
    
    result = await db.social_content.insert_one(content_dict)
    
    # Return the dictionary with the string ID to avoid serialization issues
    content_dict["_id"] = str(result.inserted_id)
    return content_dict

@router.get("/profile")
async def get_contributor_profile(contributor_id: str):
    contributor = await _find_contributor(contributor_id)
    if not contributor:
        raise HTTPException(status_code=404, detail="Contributor not found")
    posts_count = await db.social_content.count_documents({"contributor_id": _contributor_id_filter(contributor_id)})
    return {
        "contributor_id": str(contributor["_id"]),
        "name": contributor.get("name") or contributor.get("username") or "Contributor",
        "username": contributor.get("username", ""),
        "posts_count": posts_count,
    }

@router.get("/content")
async def list_contributor_content(contributor_id: str, skip: int = 0, limit: int = 20):
    contributor = await _find_contributor(contributor_id)
    contributor_name = (
        (contributor.get("name") or contributor.get("username"))
        if contributor
        else None
    ) or "Contributor"

    cursor = db.social_content.find({"contributor_id": _contributor_id_filter(contributor_id)}).sort("created_at", -1).skip(skip).limit(limit)
    contents = await cursor.to_list(length=limit)
    for c in contents:
        c["_id"] = str(c["_id"])
        c["contributor_id"] = str(c.get("contributor_id", ""))
        c["contributor_name"] = contributor_name
    return contents

@router.put("/content/{content_id}", response_model=SocialContentInDB)
async def update_content(content_id: str, content: SocialContentCreate, contributor_id: str):
    # Verify contributor exists
    contributor = await _find_contributor(contributor_id)
    if not contributor:
        raise HTTPException(status_code=404, detail="Contributor not found")
        
    try:
        obj_id = ObjectId(content_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid content ID format")

    # Check if content exists and belongs to contributor
    existing = await db.social_content.find_one({"_id": obj_id, "contributor_id": _contributor_id_filter(contributor_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Content not found or unauthorized")

    clean_title = (content.title or "").strip()
    if not clean_title:
        raise HTTPException(status_code=400, detail="Post title is required")

    duplicate = await db.social_content.find_one({
        "_id": {"$ne": obj_id},
        "title": {"$regex": f"^{re.escape(clean_title)}$", "$options": "i"}
    })
    if duplicate:
        raise HTTPException(
            status_code=409,
            detail="A post with this title already exists. Duplicate posts are not allowed."
        )

    update_data = content.model_dump()
    update_data["title"] = clean_title
    
    await db.social_content.update_one(
        {"_id": obj_id},
        {"$set": update_data}
    )
    
    updated_content = await db.social_content.find_one({"_id": obj_id})
    updated_content["_id"] = str(updated_content["_id"])
    return updated_content

@router.delete("/content/{content_id}")
async def delete_content(content_id: str, contributor_id: str):
    try:
        obj_id = ObjectId(content_id)
    except:
        raise HTTPException(status_code=400, detail="Invalid content ID format")

    # Verify content belongs to contributor
    existing = await db.social_content.find_one({"_id": obj_id, "contributor_id": _contributor_id_filter(contributor_id)})
    if not existing:
        raise HTTPException(status_code=404, detail="Content not found or unauthorized")
        
    await db.social_content.delete_one({"_id": obj_id})
    return {"message": "Content deleted successfully"}
