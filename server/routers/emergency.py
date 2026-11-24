from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Header
from bson import ObjectId
from config.db import db
from models.schemas import (
    EmergencyAlert,
    EmergencyContactCreate,
    EmergencyContactUpdate,
    HospitalAlertCreate,
)
from services.hospital_availability import is_hospital_available

router = APIRouter(
    prefix="/api/emergency",
    tags=["Crisis & Emergency Mode"]
)


# --------------------------------
# Get logged-in user's ID
# --------------------------------
async def get_current_user_id(authorization: str | None):

    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="Authentication required"
        )

    if not authorization.startswith("Bearer token_"):
        raise HTTPException(
            status_code=401,
            detail="Invalid authentication token"
        )

    user_id = authorization.replace("Bearer token_", "", 1)

    try:
        user = await db.users.find_one({
            "_id": ObjectId(user_id)
        })
    except Exception:
        raise HTTPException(
            status_code=401,
            detail="Invalid user ID"
        )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="User not found"
        )

    return user_id


async def get_current_hospital_id(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer token_"):
        raise HTTPException(status_code=401, detail="Hospital staff authentication required")

    user_id = authorization.removeprefix("Bearer token_")
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=401, detail="Invalid hospital staff token")

    user = await db.users.find_one({"_id": ObjectId(user_id)})
    if not user or user.get("role") not in {"hospital", "hospital_staff"}:
        raise HTTPException(status_code=403, detail="Hospital staff account required")
    hospital_id = user.get("hospital_id") or user.get("hospitalId")
    if not hospital_id:
        raise HTTPException(status_code=403, detail="Hospital staff account is not linked to a hospital")
    return str(hospital_id)


# --------------------------------
# Emergency Alert
# --------------------------------
@router.post("/alert")
async def log_emergency(
    alert: EmergencyAlert,
    authorization: str | None = Header(default=None)
):

    user_id = await get_current_user_id(authorization)

    event = {
        "user_id": user_id,
        "lat": alert.lat,
        "lng": alert.lng,
        "message": alert.message,
        "timestamp": datetime.utcnow().isoformat(),
        "status": "DISPATCH_NOTIFIED"
    }

    await db.emergency_logs.insert_one(event)

    return {
        "status": "activated",
        "emergency_center_contact": "108",
        "location_link": (
            f"https://maps.google.com/?q="
            f"{alert.lat},{alert.lng}"
        )
    }


@router.post("/hospital-alert")
async def send_hospital_alert(
    alert: HospitalAlertCreate,
    authorization: str | None = Header(default=None),
):
    user_id = await get_current_user_id(authorization)
    hospital_id = alert.hospital.id
    if not ObjectId.is_valid(hospital_id):
        raise HTTPException(status_code=400, detail="Invalid hospital ID")

    hospital_record = await db.hospitals.find_one({"_id": ObjectId(hospital_id)})
    if not hospital_record:
        raise HTTPException(status_code=404, detail="Hospital not found")
    if not is_hospital_available(hospital_record):
        raise HTTPException(status_code=409, detail="This hospital is currently unavailable")

    alert_id = str(uuid4())
    timestamp = datetime.now(timezone.utc).isoformat()
    hospital = {
        "id": hospital_id,
        "name": hospital_record.get("name", alert.hospital.name),
        "distance": alert.hospital.distance,
        "phone": hospital_record.get("phone") or alert.hospital.phone,
        "email": hospital_record.get("staff_email") or alert.hospital.email,
    }
    patient_context = {
        "user_id": user_id,
        "location": alert.patient_location.model_dump(exclude_none=True),
        "urgency": alert.urgency,
        "condition_summary": alert.condition_summary,
        "symptoms": alert.symptoms,
        "guidance": alert.guidance,
        "contact": alert.contact.model_dump(exclude_none=True) if alert.contact else None,
    }
    await db.hospital_alerts.insert_one({
        "alertId": alert_id,
        "status": "SENT",
        "timestamp": timestamp,
        "hospital": hospital,
        "patientContext": patient_context,
    })

    return {
        "alert_sent": True,
        "alert_id": alert_id,
        "hospital_name": hospital["name"],
        "hospital_id": hospital_id,
        "status": "SENT",
        "timestamp": timestamp,
    }


@router.get("/hospital-alerts")
async def get_hospital_alerts(
    authorization: str | None = Header(default=None),
):
    hospital_id = await get_current_hospital_id(authorization)
    alerts = await db.hospital_alerts.find(
        {"hospital.id": hospital_id}
    ).sort("timestamp", -1).to_list(length=100)
    return [
        {
            "alert_id": alert.get("alertId") or str(alert.get("_id", "")),
            "status": alert.get("status", "SENT"),
            "timestamp": alert.get("timestamp"),
            "hospital": alert.get("hospital", {}),
            "patientContext": alert.get("patientContext", {}),
        }
        for alert in alerts
    ]


@router.patch("/hospital-alerts/{alert_id}/acknowledge")
async def acknowledge_hospital_alert(
    alert_id: str,
    authorization: str | None = Header(default=None),
):
    hospital_id = await get_current_hospital_id(authorization)
    result = await db.hospital_alerts.update_one(
        {"alertId": alert_id, "hospital.id": hospital_id},
        {"$set": {
            "status": "ACKNOWLEDGED",
            "acknowledgedAt": datetime.now(timezone.utc).isoformat(),
        }},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Hospital alert not found")
    return {"alert_id": alert_id, "status": "ACKNOWLEDGED"}


# --------------------------------
# Add Emergency Contact
# --------------------------------
@router.post("/contacts")
async def add_emergency_contact(
    contact: EmergencyContactCreate,
    authorization: str | None = Header(default=None)
):

    user_id = await get_current_user_id(authorization)

    contact_data = {
        "user_id": user_id,
        "name": contact.name,
        "phone": contact.phone,
        "relation": contact.relation,
        "status": "pending",
        "created_at": datetime.utcnow().isoformat()
    }

    result = await db.emergency_contacts.insert_one(contact_data)

    return {
        "message": "Emergency contact added successfully",
        "contact": {
            "id": str(result.inserted_id),
            "name": contact.name,
            "phone": contact.phone,
            "relation": contact.relation,
            "status": "pending"
        }
    }


# --------------------------------
# Get Logged-in User's Contacts
# --------------------------------
@router.get("/contacts")
async def get_emergency_contacts(
    authorization: str | None = Header(default=None)
):

    user_id = await get_current_user_id(authorization)

    contacts = []

    cursor = db.emergency_contacts.find({
        "user_id": user_id
    })

    async for contact in cursor:
        contacts.append({
            "id": str(contact["_id"]),
            "name": contact.get("name", ""),
            "phone": contact.get("phone", ""),
            "relation": contact.get("relation", ""),
            "status": contact.get("status", "pending")
        })

    return contacts


# --------------------------------
# Update Emergency Contact
# --------------------------------
@router.put("/contacts/{contact_id}")
async def update_emergency_contact(
    contact_id: str,
    contact: EmergencyContactUpdate,
    authorization: str | None = Header(default=None)
):

    user_id = await get_current_user_id(authorization)

    update_data = contact.model_dump(exclude_none=True)

    if not update_data:
        raise HTTPException(
            status_code=400,
            detail="No changes provided"
        )

    try:
        object_id = ObjectId(contact_id)
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Invalid contact ID"
        )

    result = await db.emergency_contacts.update_one(
        {
            "_id": object_id,
            "user_id": user_id
        },
        {
            "$set": update_data
        }
    )

    if result.matched_count == 0:
        raise HTTPException(
            status_code=404,
            detail="Contact not found"
        )

    return {
        "message": "Emergency contact updated successfully"
    }


# --------------------------------
# Delete Emergency Contact
# --------------------------------
@router.delete("/contacts/{contact_id}")
async def delete_emergency_contact(
    contact_id: str,
    authorization: str | None = Header(default=None)
):

    user_id = await get_current_user_id(authorization)

    try:
        object_id = ObjectId(contact_id)
    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Invalid contact ID"
        )

    result = await db.emergency_contacts.delete_one(
        {
            "_id": object_id,
            "user_id": user_id
        }
    )

    if result.deleted_count == 0:
        raise HTTPException(
            status_code=404,
            detail="Contact not found"
        )

    return {
        "message": "Emergency contact deleted successfully"
    }