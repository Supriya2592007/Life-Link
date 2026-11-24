from fastapi import APIRouter, UploadFile, File, Form
from typing import Optional
from services.ai_service import analyze_symptoms
from config.db import db
from services.hospital_availability import is_hospital_available
from services.location_service import calculate_distance_km, estimate_travel_time_minutes

router = APIRouter(prefix="/api/triage", tags=["AI Triage"])

@router.post("/analyze")
async def analyze_symptom_endpoint(
    text: Optional[str] = Form(""),
    language: str = Form("en"),
    lat: Optional[float] = Form(None),
    lng: Optional[float] = Form(None),
    image: Optional[UploadFile] = File(None)
):
    image_bytes = None
    mime_type = "image/jpeg"

    if image:
        image_bytes = await image.read()
        mime_type = image.content_type or "image/jpeg"

    # AI Triage & Remedy Analysis
    triage_result = await analyze_symptoms(
        text=text,
        language=language,
        image_bytes=image_bytes,
        mime_type=mime_type
    )

    # Automated Specialist Hospital Matching
    matched_hospitals = []
    user_lat = lat if lat is not None else 16.9891
    user_lng = lng if lng is not None else 82.2475

    try:
        specialist = triage_result.get("specialist", "General Physician")
        cursor = db.hospitals.find()
        hospitals = await cursor.to_list(length=100)

        for h in hospitals:
            if not is_hospital_available(h):
                continue
            profile_specs = [
                profile.get("specialization")
                for profile in h.get("specialist_profiles", [])
                if profile.get("specialization")
            ]
            h_specs = list(dict.fromkeys([*h.get("specialists", []), *profile_specs]))
            coordinates = h.get("coordinates") or []
            h_lng = coordinates[0] if len(coordinates) >= 2 else h.get("lng")
            h_lat = coordinates[1] if len(coordinates) >= 2 else h.get("lat")
            if h_lat is None or h_lng is None:
                continue
            try:
                h_lat = float(h_lat)
                h_lng = float(h_lng)
            except (TypeError, ValueError):
                continue
            if not -90 <= h_lat <= 90 or not -180 <= h_lng <= 180:
                continue
            dist = calculate_distance_km(user_lat, user_lng, h_lat, h_lng)

            has_specialist = any(specialist.lower() in s.lower() for s in h_specs)

            matched_hospitals.append({
                "id": str(h.get("_id", h.get("id"))),
                "name": h.get("name", "City Care Hospital"),
                "address": h.get("address", "Nearby"),
                "distance": f"{dist:.1f} km",
                "distance_km": dist,
                "eta_minutes": estimate_travel_time_minutes(dist),
                "rating": h.get("rating", 4.5),
                "waitTime": h.get("wait_time", "15 min"),
                "availableNow": h.get("available_now", True),
                "specialists": h_specs,
                "specializations": h.get("specializations") or h_specs,
                "hasSpecialist": has_specialist,
                "phone": h.get("phone", ""),
                "lat": h_lat,
                "lng": h_lng,
                "available_now": True,
            })

        matched_hospitals.sort(key=lambda x: (x["distance_km"], not x["hasSpecialist"]))
    except Exception as err:
        print(f"Hospital matching fallback: {err}")

    triage_result["suggested_hospitals"] = matched_hospitals[:3]
    return triage_result