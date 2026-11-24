from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, EmailStr, Field
from datetime import datetime
import re
from typing import Optional

from config.db import get_db
from services.passwords import hash_password, is_password_hash, verify_password

router = APIRouter(prefix="/api/auth", tags=["Authentication"])

class SignupRequest(BaseModel):
    username: str
    email: EmailStr
    password: str = Field(min_length=8)
    address: str
    lat: Optional[float] = None
    lng: Optional[float] = None

class LoginRequest(BaseModel):
    email: str
    password: str
    role: str = "user"

@router.post("/signup")
async def signup(req: SignupRequest):
    db = get_db()
    
    # MongoDB 'users' collection lo check chesthundhi
    existing = await db.users.find_one({"$or": [{"email": req.email}, {"username": req.username}]})
    if existing:
        raise HTTPException(status_code=400, detail="Username or Email already registered")

    user_doc = {
        "username": req.username,
        "email": req.email,
        "password": req.password,
        "address": req.address,
        "lat": req.lat,
        "lng": req.lng,
        "role": "user",
        "isDonor": False,
        "bloodGroup": "O+",
        "credits": 50,
        "created_at": datetime.utcnow()
    }
    res = await db.users.insert_one(user_doc)
    return {
        "token": f"token_{str(res.inserted_id)}",
        "user": {
            "id": str(res.inserted_id),
            "username": req.username,
            "email": req.email,
            "address": req.address,
            "lat": req.lat,
            "lng": req.lng,
            "role": "user",
            "isDonor": False,
            "bloodGroup": "O+",
            "credits": 50,
        }
    }

@router.post("/login")
async def login(req: LoginRequest):
    db = get_db()

    if req.role == "doctor":
        doctor = await db.doctors.find_one({"email": req.email, "password": req.password})
        if not doctor:
            raise HTTPException(status_code=401, detail="Invalid doctor credentials")
        return {
            "token": f"doctor_token_{str(doctor['_id'])}",
            "user": {
                "id": str(doctor["_id"]),
                "username": doctor.get("name", "Doctor"),
                "email": doctor.get("email", ""),
                "role": "doctor",
                "specialization": doctor.get("specialization", "General Physician"),
            },
        }

    if req.role in ["hospital", "hospital_staff", "admin"]:
        if req.role == "admin" and req.email in ["admin", "admin@lifelink.com"] and req.password in ["admin@108", "Admin@2026"]:
            return {
                "token": "admin_session_token",
                "user": {"id": "admin_1", "username": "System Admin", "role": "admin"}
            }

        identifier = req.email.strip()
        identifier_match = {"$regex": f"^{re.escape(identifier)}$", "$options": "i"}
        staff_user = await db.users.find_one({
            "$or": [{"email": identifier_match}, {"username": identifier_match}],
            "role": {"$in": ["hospital", "hospital_staff"]},
        })
        if staff_user:
            stored_password = staff_user.get("password_hash") or staff_user.get("password", "")
            if not verify_password(req.password, stored_password):
                raise HTTPException(status_code=401, detail="Invalid credentials")

            if not is_password_hash(stored_password):
                await db.users.update_one(
                    {"_id": staff_user["_id"]},
                    {
                        "$set": {"password": hash_password(req.password)},
                        "$unset": {"password_hash": ""},
                    },
                )

            email = str(staff_user.get("email") or identifier).strip().lower()
            email_match = {"$regex": f"^{re.escape(email)}$", "$options": "i"}
            hospital = await db.hospitals.find_one({
                "$or": [
                    {"staff_email": email_match},
                    {"staffEmail": email_match},
                    {"email": email_match},
                ]
            })
            linked_hospital_id = staff_user.get("hospital_id") or staff_user.get("hospitalId")
            if hospital:
                linked_hospital_id = str(hospital["_id"])
            hospital_id = str(linked_hospital_id) if linked_hospital_id is not None else None
            if hospital_id:
                await db.users.update_one(
                    {"_id": staff_user["_id"]},
                    {"$set": {
                        "role": "hospital_staff",
                        "hospital_id": hospital_id,
                        "hospitalId": hospital_id,
                    }},
                )
            return {
                "token": f"token_{str(staff_user['_id'])}",
                "user": {
                    "id": str(staff_user["_id"]),
                    "username": staff_user.get("username", ""),
                    "email": str(staff_user.get("email", "")).strip().lower(),
                    "address": staff_user.get("address", ""),
                    "role": "hospital_staff",
                    "hospitalId": hospital_id,
                    "hospital_id": hospital_id,
                },
            }
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Normal user check in 'users' collection
    user = await db.users.find_one({
        "$or": [{"email": req.email}, {"username": req.email}],
        "password": req.password
    })
    
    if not user:
        raise HTTPException(status_code=401, detail="Invalid username/email or password")

    return {
        "token": f"token_{str(user['_id'])}",
        "user": {
            "id": str(user["_id"]),
            "username": user["username"],
            "email": user.get("email", ""),
            "address": user.get("address", ""),
            "role": user.get("role", "user"),
            "isDonor": user.get("isDonor", False),
            "bloodGroup": user.get("bloodGroup", "O+"),
            "credits": user.get("credits", 50),
        }
    }