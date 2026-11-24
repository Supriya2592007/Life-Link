from collections.abc import Mapping


_UNAVAILABLE_STATES = {
    "closed",
    "disabled",
    "full",
    "fully booked",
    "inactive",
    "maintenance",
    "offline",
    "not available",
    "not currently available",
    "not accepting patients",
    "pending",
    "pending approval",
    "rejected",
    "suspended",
    "unavailable",
}


def is_hospital_available(hospital: Mapping) -> bool:
    available_now = hospital.get("available_now", hospital.get("availableNow", True))
    unavailable_flag = str(available_now).strip().casefold().replace("_", " ").replace("-", " ")
    if available_now is False or unavailable_flag in _UNAVAILABLE_STATES | {"false", "0", "no"}:
        return False

    for field in ("status", "availability", "availability_status", "doctor_status"):
        state = str(hospital.get(field, "")).strip().casefold().replace("_", " ").replace("-", " ")
        if state in _UNAVAILABLE_STATES:
            return False
    return True
