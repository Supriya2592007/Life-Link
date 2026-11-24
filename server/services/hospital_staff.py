import re
import secrets
from collections.abc import Mapping

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from services.passwords import hash_password, is_password_hash


_STAFF_ROLES = {"hospital", "hospital_staff"}
_STAFF_COLLECTIONS = ("staff", "hospital_staff")


def _normalized_email(*values: object) -> str:
    for value in values:
        email = str(value or "").strip().casefold()
        if email:
            return email
    return ""


def _hospital_id_values(hospital_id: object) -> list:
    identifier = str(hospital_id)
    values = [identifier]
    if ObjectId.is_valid(identifier):
        values.insert(0, ObjectId(identifier))
    return values


async def _find_legacy_staff(db, hospital: Mapping, email: str):
    hospital_id = hospital.get("_id")
    email_match = {"$regex": f"^{re.escape(email)}$", "$options": "i"} if email else None
    for collection_name in _STAFF_COLLECTIONS:
        collection = db[collection_name]
        queries = []
        if email_match:
            queries.extend([{"email": email_match}, {"staff_email": email_match}, {"username": email_match}])
        if hospital_id is not None:
            ids = _hospital_id_values(hospital_id)
            queries.extend([
                {"hospital_id": {"$in": ids}},
                {"hospitalId": {"$in": ids}},
            ])
        for query in queries:
            staff = await collection.find_one(query)
            if staff:
                return staff
    return None


async def backfill_hospital_staff_accounts(
    db,
    provision_missing: bool = False,
) -> dict[str, object]:
    linked = 0
    created = 0
    missing_credentials = 0
    credentials = []

    async for hospital in db.hospitals.find():
        hospital_id = hospital.get("_id")
        if hospital_id is None:
            continue
        hospital_id_string = str(hospital_id)
        ids = _hospital_id_values(hospital_id)
        email = _normalized_email(
            hospital.get("staff_email"),
            hospital.get("staffEmail"),
            hospital.get("email"),
        )
        email_match = {"$regex": f"^{re.escape(email)}$", "$options": "i"} if email else None

        user = None
        if email_match:
            user = await db.users.find_one({"email": email_match})
        if user is None:
            user = await db.users.find_one({
                "$or": [
                    {"hospital_id": {"$in": ids}},
                    {"hospitalId": {"$in": ids}},
                ]
            })

        legacy_staff = None
        if user is None:
            legacy_staff = await _find_legacy_staff(db, hospital, email)
            if legacy_staff:
                legacy_email = _normalized_email(
                    legacy_staff.get("email"),
                    legacy_staff.get("staff_email"),
                    legacy_staff.get("username"),
                )
                email = email or legacy_email
                email_match = {"$regex": f"^{re.escape(email)}$", "$options": "i"} if email else None
                if email_match:
                    user = await db.users.find_one({"email": email_match})

        if user is None:
            password = (
                hospital.get("staff_password")
                or hospital.get("staffPassword")
                or hospital.get("password")
                or (legacy_staff or {}).get("password")
                or (legacy_staff or {}).get("password_hash")
            )
            if not password and provision_missing:
                password = secrets.token_urlsafe(12)
                email = email or f"hospital-{hospital_id_string}@lifelink.local"
                credentials.append({
                    "hospitalName": hospital.get("name", "Partner hospital"),
                    "email": email,
                    "temporaryPassword": password,
                })
            if not email or not password:
                missing_credentials += 1
                continue
            password = str(password)
            try:
                await db.users.insert_one({
                    "username": hospital.get("staff_username") or hospital.get("name") or email,
                    "email": email,
                    "password": password if is_password_hash(password) else hash_password(password),
                    "role": "hospital_staff",
                    "hospital_id": hospital_id_string,
                    "hospitalId": hospital_id_string,
                })
                created += 1
                await db.hospitals.update_one(
                    {"_id": hospital_id},
                    {"$set": {
                        "staff_email": email,
                        "staff_username": hospital.get("staff_username") or hospital.get("name") or email,
                    }},
                )
            except DuplicateKeyError:
                existing_user = await db.users.find_one({"email": email_match})
                if not existing_user:
                    raise
                user = existing_user

        if user is not None:
            role = user.get("role")
            same_staff_email = bool(
                email_match
                and _normalized_email(user.get("email")) == email
            )
            already_linked = any(
                str(user.get(field, "")) == hospital_id_string
                for field in ("hospital_id", "hospitalId")
            )
            if role in _STAFF_ROLES or same_staff_email or already_linked:
                account_update = {
                    "role": "hospital_staff",
                    "hospital_id": hospital_id_string,
                    "hospitalId": hospital_id_string,
                }
                stored_password = user.get("password_hash") or user.get("password")
                if stored_password and not is_password_hash(str(stored_password)):
                    account_update["password"] = hash_password(str(stored_password))
                await db.users.update_one({"_id": user["_id"]}, {"$set": account_update})
                if email:
                    await db.hospitals.update_one(
                        {"_id": hospital_id},
                        {"$set": {"staff_email": email}},
                    )
                linked += 1

    return {
        "linked": linked,
        "created": created,
        "missing_credentials": missing_credentials,
        "credentials": credentials,
    }
