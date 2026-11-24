from datetime import datetime
import re
from typing import Literal, Optional
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError

from config.db import db
from models.schemas import AppointmentCreate, DiscoveryBookingCreate, HospitalBedsUpdate, HospitalBloodRequestCreate, HospitalCreate, HospitalUpdate, SpecialistAvailabilityUpdate, SpecialistCreate, TreatmentCreate
from services.hospital_availability import is_hospital_available
from services.location_service import calculate_distance_km, estimate_travel_time_minutes
from services.passwords import hash_password


class BookingStatusUpdate(BaseModel):
    status: Literal["Confirmed", "Completed", "Cancelled"]

router = APIRouter(prefix="/api/hospitals", tags=["Care Discovery & Appointments"])


def is_specialty_on_duty(hospital: dict, specialty: str | None) -> bool:
    if not specialty:
        return True
    availability = hospital.get("specialist_availability") or {}
    normalized_specialty = specialty.strip().casefold()
    for configured_specialty, on_duty in availability.items():
        if str(configured_specialty).strip().casefold() == normalized_specialty:
            return on_duty is not False
    return True


def filter_active_treatments(hospital: dict) -> list[dict]:
    return [
        treatment
        for treatment in hospital.get("treatments") or []
        if treatment.get("active", True) is not False
        and is_specialty_on_duty(hospital, treatment.get("specialization"))
    ]


def serialize_hospital(hospital: dict, lat: float | None = None, lng: float | None = None) -> dict:
    coordinates = hospital.get("coordinates") or []
    stored_lng = coordinates[0] if isinstance(coordinates, (list, tuple)) and len(coordinates) >= 2 else hospital.get("lng")
    stored_lat = coordinates[1] if isinstance(coordinates, (list, tuple)) and len(coordinates) >= 2 else hospital.get("lat")
    try:
        stored_lat = float(stored_lat) if stored_lat is not None else None
        stored_lng = float(stored_lng) if stored_lng is not None else None
    except (TypeError, ValueError):
        stored_lat = stored_lng = None
    if stored_lat is not None and (
        stored_lng is None
        or not -90 <= stored_lat <= 90
        or not -180 <= stored_lng <= 180
    ):
        stored_lat = stored_lng = None
    distance = None
    if lat is not None and lng is not None and stored_lat is not None and stored_lng is not None:
        distance = calculate_distance_km(lat, lng, stored_lat, stored_lng)
    eta_minutes = estimate_travel_time_minutes(distance) if distance is not None else None

    treatments = filter_active_treatments(hospital)
    prices = []
    for item in treatments:
        value = item.get("price", item.get("starting_price"))
        try:
            if value is not None and str(value).strip() != "":
                prices.append(float(value))
        except (TypeError, ValueError):
            continue
    return {
        "id": str(hospital["_id"]),
        "name": hospital.get("name", ""),
        "address": hospital.get("address", ""),
        "city": hospital.get("city", ""),
        "phone": hospital.get("phone", ""),
        "specialists": hospital.get("specialists", []),
        "description": hospital.get("description", ""),
        "conditions": hospital.get("conditions") or [],
        "specializations": hospital.get("specializations") or hospital.get("specialists") or [],
        "treatments": treatments,
        "specialist_profiles": hospital.get("specialist_profiles") or [],
        "specialist_availability": hospital.get("specialist_availability", {}),
        "lat": stored_lat,
        "lng": stored_lng,
        "total_beds": hospital.get("total_beds", 0),
        "icu_beds": hospital.get("icu_beds", 0),
        "available_beds": hospital.get("available_beds", 0),
        "available_icu_beds": hospital.get("available_icu_beds", hospital.get("icu_beds", 0)),
        "doctor_status": hospital.get("doctor_status", "Available"),
        "status": hospital.get("status", ""),
        "available_now": hospital.get("available_now", True),
        "rating": hospital.get("rating", 4.5),
        "wait_time": hospital.get("wait_time", "15 min"),
        "distance_km": distance,
        "distance": f"{distance:.1f} km" if distance is not None else "Nearby",
        "eta_minutes": eta_minutes,
        "starting_price": min(prices) if prices else None,
    }


def parse_object_id(hospital_id: str) -> ObjectId:
    if not ObjectId.is_valid(hospital_id):
        raise HTTPException(status_code=400, detail="Invalid hospital ID")
    return ObjectId(hospital_id)


def hospital_id_values(hospital_id: str | ObjectId) -> list:
    identifier = str(hospital_id)
    values = [identifier]
    if ObjectId.is_valid(identifier):
        values.insert(0, ObjectId(identifier))
    return values


def hospital_id_filter(hospital_id: str | ObjectId) -> dict:
    return {"_id": {"$in": hospital_id_values(hospital_id)}}


def require_admin_access(authorization: Optional[str]) -> None:
    if authorization != "Bearer admin_session_token":
        raise HTTPException(status_code=403, detail="Administrator access is required")


@router.get("")
async def get_hospitals(
    lat: Optional[float] = Query(default=None),
    lng: Optional[float] = Query(default=None),
    specialist: Optional[str] = Query(default=None),
    treatment: Optional[str] = Query(default=None),
    search: str = Query(default=""),
    location: Optional[str] = Query(default=None),
    max_price: Optional[float] = Query(default=None, ge=0),
    max_starting_price: Optional[float] = Query(default=None, ge=0),
    available_only: bool = Query(default=False),
):
    query = {}
    filters = []
    if search:
        filters.append({"$or": [
            {"name": {"$regex": search, "$options": "i"}},
            {"specialists": {"$regex": search, "$options": "i"}},
            {"address": {"$regex": search, "$options": "i"}},
            {"description": {"$regex": search, "$options": "i"}},
            {"conditions": {"$regex": search, "$options": "i"}},
            {"treatments.name": {"$regex": search, "$options": "i"}},
        ]})
    if location:
        filters.append({"$or": [
            {"address": {"$regex": location, "$options": "i"}},
            {"city": {"$regex": location, "$options": "i"}},
        ]})
    if filters:
        query["$and"] = filters

    hospitals = []
    price_limit = max_price if max_price is not None else max_starting_price
    async for raw_hospital in db.hospitals.find(query):
        if available_only and not is_hospital_available(raw_hospital):
            continue
        hospital = serialize_hospital(raw_hospital, lat, lng)
        if available_only and lat is not None and lng is not None and hospital["distance_km"] is None:
            continue
        profiles = [
            item for item in hospital["specialist_profiles"]
            if item.get("active", True) is not False
            and hospital["specialist_availability"].get(item.get("specialization"), True) is not False
        ]
        treatments = hospital["treatments"]
        relevant_prices = []
        if specialist:
            profiles = [
                item for item in profiles
                if specialist.lower() in str(item.get("name", "")).lower()
                or specialist.lower() in str(item.get("specialization", "")).lower()
            ]
            relevant_prices.extend(
                float(item["consultation_fee"])
                for item in profiles
                if item.get("consultation_fee") is not None
            )
            if not profiles or (price_limit is not None and not any(price <= price_limit for price in relevant_prices)):
                continue
        if treatment:
            treatments = [
                item for item in treatments
                if treatment.lower() in str(item.get("name", "")).lower()
                or treatment.lower() in str(item.get("specialization", "")).lower()
            ]
            relevant_prices.extend(
                float(item["price"])
                for item in treatments
                if item.get("price") is not None
            )
            if not treatments or (price_limit is not None and not any(price <= price_limit for price in relevant_prices)):
                continue
        if not specialist and not treatment:
            relevant_prices = [
                float(item.get("consultation_fee"))
                for item in profiles
                if item.get("consultation_fee") is not None
            ] + [
                float(item.get("price"))
                for item in treatments
                if item.get("price") is not None
            ]
            if price_limit is not None and (not relevant_prices or min(relevant_prices) > price_limit):
                continue
        hospital["specialist_profiles"] = profiles
        hospital["treatments"] = treatments
        hospital["relevant_starting_price"] = min(relevant_prices) if relevant_prices else None
        hospitals.append(hospital)
    if lat is not None and lng is not None:
        hospitals.sort(key=lambda hospital: hospital["distance_km"] if hospital["distance_km"] is not None else float("inf"))
    return hospitals


async def resolve_hospital_id(hospital_id: Optional[str], authorization: Optional[str]) -> str:
    if not authorization or not authorization.startswith("Bearer token_"):
        raise HTTPException(status_code=401, detail="Hospital staff identity is required")

    user_id = authorization.removeprefix("Bearer token_")
    user = await db.users.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
    if not user or user.get("role") not in {"hospital", "hospital_staff"}:
        raise HTTPException(status_code=403, detail="Hospital staff account required")

    linked_id = user.get("hospital_id") or user.get("hospitalId")
    email = str(user.get("email", "")).strip().lower()
    hospital = None
    if email:
        email_match = {"$regex": f"^{re.escape(email)}$", "$options": "i"}
        hospital = await db.hospitals.find_one({
            "$or": [
                {"staff_email": email_match},
                {"staffEmail": email_match},
                {"email": email_match},
            ]
        })
    if hospital is None and linked_id:
        hospital = await db.hospitals.find_one(hospital_id_filter(linked_id))
    if hospital is None:
        raise HTTPException(status_code=404, detail="Hospital not found")

    resolved_id = str(hospital["_id"])
    if hospital_id and str(hospital_id) != resolved_id:
        raise HTTPException(status_code=403, detail="Hospital access is restricted to the linked hospital")
    if (
        str(linked_id or "") != resolved_id
        or user.get("role") != "hospital_staff"
        or user.get("hospital_id") != resolved_id
    ):
        await db.users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "role": "hospital_staff",
                "hospital_id": resolved_id,
                "hospitalId": resolved_id,
            }},
        )
    return resolved_id


async def require_hospital_id(hospital_id: Optional[str], authorization: Optional[str]) -> str:
    if not authorization or not authorization.startswith("Bearer token_"):
        raise HTTPException(status_code=401, detail="Hospital staff identity is required")
    return await resolve_hospital_id(hospital_id, authorization)


@router.get("/my-hospital")
async def get_my_hospital(
    hospital_id: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
):
    resolved_id = await require_hospital_id(hospital_id, authorization)
    hospital = await db.hospitals.find_one(hospital_id_filter(resolved_id))
    if not hospital:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return serialize_hospital(hospital)


@router.post("")
async def add_hospital(
    hospital: HospitalCreate,
    authorization: Optional[str] = Header(default=None),
):
    require_admin_access(authorization)
    document = hospital.model_dump()
    staff_email = str(document.pop("staff_email")).strip().casefold()
    temporary_password = document.pop("temporary_password")
    staff_username = hospital.name.strip()
    email_match = {"$regex": f"^{re.escape(staff_email)}$", "$options": "i"}
    existing_hospital_staff = await db.hospitals.find_one(
        {"$or": [
            {"staff_email": email_match},
            {"staffEmail": email_match},
            {"email": email_match},
            {"staff_username": staff_username},
        ]},
        {"_id": 1, "staff_email": 1, "staffEmail": 1, "email": 1, "staff_username": 1},
    )
    if existing_hospital_staff:
        existing_email = str(
            existing_hospital_staff.get("staff_email")
            or existing_hospital_staff.get("staffEmail")
            or existing_hospital_staff.get("email")
            or ""
        ).strip().casefold()
        if existing_email == staff_email:
            raise HTTPException(status_code=400, detail="Hospital staff email already exists")
        raise HTTPException(status_code=400, detail="Hospital staff username already exists")

    existing_user = await db.users.find_one({"email": email_match})
    if existing_user:
        if existing_user.get("role") not in {"hospital", "hospital_staff"}:
            raise HTTPException(status_code=409, detail="This email is already used by another account")
        existing_link = existing_user.get("hospital_id") or existing_user.get("hospitalId")
        if existing_link and str(existing_link) not in {"", "None"}:
            raise HTTPException(status_code=409, detail="This staff account is already linked to a hospital")

    document["staff_email"] = staff_email
    document["staff_username"] = staff_username
    document["coordinates"] = [hospital.lng, hospital.lat]
    document.pop("lat", None)
    document.pop("lng", None)
    result = await db.hospitals.insert_one(document)
    created = await db.hospitals.find_one({"_id": result.inserted_id})
    hospital_id = str(result.inserted_id)
    try:
        staff_user = {
            "username": staff_username,
            "email": staff_email,
            "password": hash_password(temporary_password),
            "role": "hospital_staff",
            "hospital_id": hospital_id,
            "hospitalId": hospital_id,
            "updated_at": datetime.utcnow(),
        }
        if existing_user:
            await db.users.update_one(
                {"_id": existing_user["_id"]},
                {"$set": staff_user},
            )
        else:
            staff_user["created_at"] = datetime.utcnow()
            await db.users.insert_one(staff_user)
    except DuplicateKeyError as exc:
        await db.hospitals.delete_one({"_id": result.inserted_id})
        if "email" in str(exc).lower():
            raise HTTPException(status_code=400, detail="Hospital staff email already exists") from exc
        raise HTTPException(status_code=400, detail="Hospital staff username already exists") from exc
    except Exception:
        await db.hospitals.delete_one({"_id": result.inserted_id})
        raise
    return {
        "hospital": serialize_hospital(created),
        "credentials": {"email": staff_email, "temporaryPassword": temporary_password},
    }


@router.get("/{hospital_id}")
async def get_hospital(hospital_id: str):
    hospital = await db.hospitals.find_one({"_id": parse_object_id(hospital_id)})
    if not hospital:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return serialize_hospital(hospital)


@router.get("/{hospital_id}/bookings")
async def get_hospital_bookings(
    hospital_id: str,
    authorization: Optional[str] = Header(default=None),
):
    hospital_id = await require_hospital_id(hospital_id, authorization)
    bookings = []
    async for booking in db.bookings.find({"hospitalId": {"$in": hospital_id_values(hospital_id)}}).sort("created_at", -1):
        bookings.append({
            "id": str(booking["_id"]),
            "userId": booking.get("userId", ""),
            "hospitalId": booking.get("hospitalId", hospital_id),
            "hospitalName": booking.get("hospitalName", ""),
            "patientName": booking.get("patientName", ""),
            "notes": booking.get("notes", ""),
            "specialist": booking.get("specialist", ""),
            "appointmentDate": booking.get("appointmentDate", ""),
            "timeSlot": booking.get("timeSlot", ""),
            "appointmentTime": booking.get("appointmentTime", booking.get("timeSlot", "")),
            "paymentStatus": booking.get("paymentStatus", "PENDING"),
            "appointmentType": booking.get("appointmentType", "legacy"),
            "status": booking.get("status", "Confirmed"),
            "createdAt": booking.get("created_at"),
        })
    return bookings


@router.patch("/bookings/{booking_id}/status")
async def update_booking_status(
    booking_id: str,
    update: BookingStatusUpdate,
    authorization: Optional[str] = Header(default=None),
):
    if not ObjectId.is_valid(booking_id):
        raise HTTPException(status_code=400, detail="Invalid booking ID")
    booking_filter = {"_id": ObjectId(booking_id)}
    linked_hospital_id = await require_hospital_id(None, authorization)
    booking_filter["hospitalId"] = {"$in": hospital_id_values(linked_hospital_id)}
    result = await db.bookings.update_one(
        booking_filter,
        {"$set": {"status": update.status}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Booking not found")
    return {"success": True, "id": booking_id, "status": update.status}


@router.patch("/{hospital_id}/beds")
async def update_hospital_beds(
    hospital_id: str,
    update: HospitalBedsUpdate,
    authorization: Optional[str] = Header(default=None),
):
    object_id = parse_object_id(await require_hospital_id(hospital_id, authorization))
    result = await db.hospitals.update_one(
        {"_id": object_id},
        {"$set": {
            "available_beds": update.available_beds,
            "available_icu_beds": update.icu_beds,
            "icu_beds": update.icu_beds,
            "wait_time": update.wait_time,
        }},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return serialize_hospital(await db.hospitals.find_one({"_id": object_id}))


@router.patch("/{hospital_id}/specialists")
async def update_specialist_availability(
    hospital_id: str,
    update: SpecialistAvailabilityUpdate,
    authorization: Optional[str] = Header(default=None),
):
    object_id = parse_object_id(await require_hospital_id(hospital_id, authorization))
    hospital = await db.hospitals.find_one({"_id": object_id})
    if not hospital:
        raise HTTPException(status_code=404, detail="Hospital not found")
    if update.specialist not in hospital.get("specialists", []):
        raise HTTPException(status_code=400, detail="Specialist is not registered at this hospital")
    result = await db.hospitals.update_one(
        {"_id": object_id},
        {"$set": {f"specialist_availability.{update.specialist}": update.on_duty}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return serialize_hospital(await db.hospitals.find_one({"_id": object_id}))


@router.put("/{hospital_id}")
async def update_hospital(
    hospital_id: str,
    hospital: HospitalUpdate,
    authorization: Optional[str] = Header(default=None),
):
    if authorization == "Bearer admin_session_token":
        resolved_id = hospital_id
    else:
        resolved_id = await require_hospital_id(hospital_id, authorization)
    object_id = parse_object_id(resolved_id)
    updates = {key: value for key, value in hospital.model_dump(exclude_unset=True).items() if value is not None}
    if "lat" in updates or "lng" in updates:
        current = await db.hospitals.find_one({"_id": object_id})
        if not current:
            raise HTTPException(status_code=404, detail="Hospital not found")
        coordinates = current.get("coordinates", [None, None])
        updates["coordinates"] = [updates.pop("lng", coordinates[0]), updates.pop("lat", coordinates[1])]
    if not updates:
        raise HTTPException(status_code=400, detail="No hospital fields to update")

    result = await db.hospitals.update_one({"_id": object_id}, {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return serialize_hospital(await db.hospitals.find_one({"_id": object_id}))


@router.post("/{hospital_id}/specialists")
async def add_specialist(hospital_id: str, specialist: SpecialistCreate, authorization: Optional[str] = Header(default=None)):
    resolved_id = await require_hospital_id(hospital_id, authorization)
    specialist_data = specialist.model_dump(mode="json")
    specialist_data["id"] = str(uuid4())
    specialist_data["hospital_id"] = resolved_id
    for schedule in specialist_data["schedule"]:
        schedule["id"] = str(uuid4())
    result = await db.hospitals.update_one(
        {"_id": parse_object_id(resolved_id)},
        {"$push": {"specialist_profiles": specialist_data}, "$addToSet": {"specialists": specialist.specialization}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return specialist_data


@router.post("/{hospital_id}/treatments")
async def add_treatment(hospital_id: str, treatment: TreatmentCreate, authorization: Optional[str] = Header(default=None)):
    resolved_id = await require_hospital_id(hospital_id, authorization)
    treatment_data = treatment.model_dump()
    treatment_data["id"] = str(uuid4())
    treatment_data["hospital_id"] = resolved_id
    result = await db.hospitals.update_one({"_id": parse_object_id(resolved_id)}, {"$push": {"treatments": treatment_data}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return treatment_data


@router.delete("/{hospital_id}")
async def delete_hospital(hospital_id: str):
    result = await db.hospitals.delete_one({"_id": parse_object_id(hospital_id)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Hospital not found")
    return {"message": "Hospital deleted successfully", "id": hospital_id}


@router.post("/book")
async def book_appointment(appointment: AppointmentCreate):
    await db.appointments.insert_one(appointment.model_dump())
    return {
        "status": "confirmed",
        "appointment_id": f"LL-{abs(hash(appointment.phone + appointment.time)) % 1000000}",
        "details": appointment,
    }


@router.post("/my-hospital/blood-request")
async def broadcast_hospital_blood_request(
    request: HospitalBloodRequestCreate,
    hospital_id: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
):
    resolved_id = await require_hospital_id(hospital_id, authorization)
    hospital = await db.hospitals.find_one(hospital_id_filter(resolved_id))
    if not hospital:
        raise HTTPException(status_code=404, detail="Hospital not found")
    document = request.model_dump(by_alias=False)
    document.update({
        "bloodGroup": document.pop("blood_group"),
        "hospitalName": hospital.get("name", ""),
        "hospitalId": resolved_id,
        "requesterName": document.pop("requester_name"),
        "requesterPhone": document.pop("requester_phone"),
        "status": "active",
        "isHospitalVerified": True,
        "created_at": datetime.utcnow(),
    })
    result = await db.blood_requests.insert_one(document)
    return {"success": True, "id": str(result.inserted_id), "hospitalName": hospital.get("name", "")}


@router.get("/my-hospital/queue")
async def get_hospital_queue(
    hospital_id: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
):
    resolved_id = await require_hospital_id(hospital_id, authorization)
    bookings = [
        {"id": str(item["_id"]), "type": "booking", **{key: value for key, value in item.items() if key != "_id"}}
        async for item in db.appointments.find({"hospital_id": {"$in": hospital_id_values(resolved_id)}}).sort("created_at", -1).limit(25)
    ]
    new_bookings = [
        {"id": str(item["_id"]), "type": "booking", **{key: value for key, value in item.items() if key != "_id"}}
        async for item in db.bookings.find({"hospitalId": {"$in": hospital_id_values(resolved_id)}}).sort("created_at", -1).limit(25)
    ]
    triage = [
        {"id": str(item["_id"]), "type": "triage", **{key: value for key, value in item.items() if key != "_id"}}
        async for item in db.triage_requests.find({"hospitalId": {"$in": hospital_id_values(resolved_id)}}).sort("created_at", -1).limit(25)
    ]
    return sorted(bookings + new_bookings + triage, key=lambda item: item.get("created_at", datetime.min), reverse=True)[:25]