import os
import json
import re
import logging
from pathlib import Path
from typing import List, Literal, Optional
import requests
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from groq import AsyncGroq
from dotenv import load_dotenv


def _load_env_file() -> None:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / ".env",
        here.parent / ".env",
    ]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / ".env")

    for env_path in candidates:
        if env_path.is_file():
            load_dotenv(env_path, override=True)
            break


_load_env_file()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
_raw_groq_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip() or "openai/gpt-oss-20b"


def get_active_groq_model(preferred_model: str, api_key: str) -> str:
    if not api_key:
        return preferred_model
    try:
        res = requests.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=3,
        )
        if res.ok:
            model_ids = [m.get("id") for m in res.json().get("data", []) if m.get("id")]
            if preferred_model in model_ids:
                return preferred_model
            for candidate in ("openai/gpt-oss-20b", "openai/gpt-oss-120b"):
                if candidate in model_ids:
                    return candidate
            for mid in model_ids:
                if "whisper" not in mid.lower():
                    return mid
    except Exception:
        pass
    return preferred_model


GROQ_MODEL = get_active_groq_model(_raw_groq_model, GROQ_API_KEY)

logging.getLogger("google_genai").setLevel(logging.ERROR)

_gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
_groq_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

print(
    f"[TRIAGE] GROQ_KEY_LOADED={bool(GROQ_API_KEY)} "
    f"GEMINI_KEY_LOADED={bool(GEMINI_API_KEY)} "
    f"GROQ_MODEL={GROQ_MODEL} GEMINI_MODEL={GEMINI_MODEL}",
    flush=True,
)


class TriageSchema(BaseModel):
    disease_name: str = Field(description="Most likely condition(s) or symptom-based observation, not a definitive diagnosis.")
    cause: str = Field(description="Concise likely cause in 1-2 sentences.")
    urgency: Literal["Critical", "High", "Medium", "Low"]
    triggerEmergency: bool
    specialist: str
    remedies: List[str]
    precautions: List[str]
    visual_findings: str
    guidance: str


CRITICAL_KEYWORDS = [
    "chest pain", "pain in my heart", "heart pain", "heart attack",
    "difficulty breathing", "shortness of breath", "breathless",
    "unconscious", "stroke", "paralysis", "severe bleeding",
    "heavy bleeding", "head trauma", "sudden numbness", "choking",
    "poison", "snake bite", "electric shock"
]

SYSTEM_INSTRUCTION = (
    "You are a fast, cautious medical triage AI assisting patients before they see a doctor. "
    "Analyze every symptom description or attached medical image across all medical specialties, "
    "handling typos and misspellings naturally (for example, 'asthama' means asthma). "
    "1. Always provide the most likely potential condition(s) in `disease_name`.\n"
    "2. Give a concise 1-2 sentence `cause`.\n"
    "3. Set `urgency` to Critical, High, Medium, or Low.\n"
    "4. Set `triggerEmergency` to true ONLY for Critical/life-threatening cases.\n"
    "5. Recommend the exact right `specialist` (e.g., General Physician, Neurologist, Pulmonologist, "
    "Orthopedics, Dermatologist, Cardiologist, Emergency Medicine).\n"
    "6. Provide 3 practical `remedies`, 2-3 `precautions`, `visual_findings` (or 'none' if no image), "
    "and 1-2 sentence `guidance` in the requested target language.\n"
    "Return ONLY valid JSON with keys: disease_name, cause, urgency, triggerEmergency, "
    "specialist, remedies, precautions, visual_findings, guidance."
)


def rule_based_triage(text: str):
    t = text.lower()
    for kw in CRITICAL_KEYWORDS:
        if kw in t:
            return {
                "disease_name": "Potential emergency condition",
                "cause": "Reported red-flag symptom requires immediate medical evaluation.",
                "urgency": "Critical",
                "triggerEmergency": True,
                "specialist": "Cardiologist" if ("heart" in t or "chest" in t) else "Emergency Medicine",
                "remedies": [
                    "Call emergency helpline (108) immediately.",
                    "Sit down and rest; avoid any exertion.",
                    "Loosen tight clothing and take slow breaths."
                ],
                "precautions": [
                    "Do NOT drive yourself to the hospital.",
                    "Avoid heavy food, caffeine, or sudden movement."
                ],
                "visual_findings": "Potential acute distress based on reported symptoms.",
                "guidance": "Seek immediate emergency medical care without delay."
            }
    return None


def _parse_json_text(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty model response.")

    fenced_match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.IGNORECASE | re.DOTALL)
    candidate = fenced_match.group(1).strip() if fenced_match else text

    start_idx = candidate.find("{")
    if start_idx < 0:
        raise ValueError("No JSON object found in model response.")

    parsed, _ = json.JSONDecoder().raw_decode(candidate[start_idx:])
    if not isinstance(parsed, dict):
        raise ValueError("Parsed response is not a JSON object.")
    return parsed


def extract_json_response(response) -> dict:
    if getattr(response, "parsed", None):
        parsed_obj = response.parsed
        return parsed_obj.model_dump() if hasattr(parsed_obj, "model_dump") else dict(parsed_obj)

    response_text = (getattr(response, "text", None) or "").strip()
    if not response_text:
        parts = []
        for candidate in getattr(response, "candidates", []) or []:
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", []) or []:
                part_text = getattr(part, "text", None)
                if part_text:
                    parts.append(part_text)
        response_text = "".join(parts).strip()

    return _parse_json_text(response_text)


def normalize_triage_result(result: dict, language: str) -> dict:
    normalized = {
        "disease_name": result.get("disease_name") or result.get("predicted_condition") or "Symptom-based observation",
        "cause": result.get("cause") or result.get("likely_cause") or "Needs clinical evaluation to confirm.",
        "urgency": result.get("urgency") if result.get("urgency") in {"Critical", "High", "Medium", "Low"} else "Medium",
        "triggerEmergency": bool(result.get("triggerEmergency", result.get("trigger_emergency", False))),
        "specialist": result.get("specialist") or "General Physician",
        "remedies": result.get("remedies") or [],
        "precautions": result.get("precautions") or [],
        "visual_findings": result.get("visual_findings") or "none",
        "guidance": result.get("guidance") or "Please consult a healthcare professional for evaluation."
    }

    if isinstance(normalized["remedies"], str):
        normalized["remedies"] = [normalized["remedies"]]
    if isinstance(normalized["precautions"], str):
        normalized["precautions"] = [normalized["precautions"]]

    normalized["remedies"] = [str(item) for item in normalized["remedies"] if str(item).strip()] or [
        "Rest in a comfortable position and stay hydrated."
    ]
    normalized["precautions"] = [str(item) for item in normalized["precautions"] if str(item).strip()] or [
        "Consult a doctor if symptoms worsen or persist."
    ]
    normalized["visual_findings"] = str(normalized["visual_findings"])
    normalized["guidance"] = str(normalized["guidance"])
    return normalized


async def _call_groq(text: str, language: str) -> dict:
    if not _groq_client:
        raise ValueError("GROQ_API_KEY not configured.")

    completion = await _groq_client.chat.completions.create(
        model=GROQ_MODEL,
        temperature=0.2,
        max_tokens=900,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": SYSTEM_INSTRUCTION},
            {"role": "user", "content": f"Symptoms: {text}\nTarget language: {language}"}
        ],
    )
    content = completion.choices[0].message.content or ""
    return _parse_json_text(content)


async def _call_gemini(text: str, language: str, image_bytes: Optional[bytes] = None, mime_type: str = "image/jpeg") -> dict:
    if not _gemini_client:
        raise ValueError("GEMINI_API_KEY not configured.")

    contents = []
    if image_bytes:
        contents.append(types.Part.from_bytes(data=image_bytes, mime_type=mime_type or "image/jpeg"))
    contents.append(f"Symptoms: {text}\nTarget language: {language}")

    response = await _gemini_client.aio.models.generate_content(
        model=GEMINI_MODEL,
        contents=contents,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            temperature=0.2,
            max_output_tokens=1500,
            response_mime_type="application/json",
            response_schema=TriageSchema,
        )
    )
    return extract_json_response(response)


async def analyze_symptoms(
    text: str,
    language: str = "en",
    image_bytes: Optional[bytes] = None,
    mime_type: str = "image/jpeg",
):
    text = (text or "").strip()
    language = (language or "en").strip()
    quick_match = rule_based_triage(text)

    providers = []
    if image_bytes is not None:
        if _gemini_client:
            providers.append(("gemini", lambda: _call_gemini(text, language, image_bytes, mime_type)))
        if _groq_client:
            providers.append(("groq", lambda: _call_groq(text, language)))
    else:
        if _groq_client:
            providers.append(("groq", lambda: _call_groq(text, language)))
        if _gemini_client:
            providers.append(("gemini", lambda: _call_gemini(text, language, None, mime_type)))

    provider_errors = []
    for provider_name, call_fn in providers:
        try:
            raw_result = await call_fn()
            result = normalize_triage_result(raw_result, language)

            if quick_match:
                result["urgency"] = "Critical"
                result["triggerEmergency"] = True
                if result.get("specialist") in {None, "", "General Physician"}:
                    result["specialist"] = quick_match["specialist"]

            return result

        except Exception as e:
            error = f"{provider_name}:{type(e).__name__}: {e}"
            provider_errors.append(error)
            print(f"[TRIAGE] provider={provider_name} failed: {error}", flush=True)

    if not providers:
        missing_keys = []
        if not GROQ_API_KEY:
            missing_keys.append("GROQ_API_KEY")
        if not GEMINI_API_KEY:
            missing_keys.append("GEMINI_API_KEY")
        provider_errors.append(
            "No provider is available; missing " + ", ".join(missing_keys)
            if missing_keys else "No provider client is available."
        )

    if provider_errors:
        print(f"[TRIAGE FALLBACK] {' | '.join(provider_errors)}", flush=True)

    if quick_match:
        return quick_match

    return {
        "disease_name": "Unable to determine from available information",
        "cause": "Analysis service is temporarily busy. Please try again in a moment.",
        "urgency": "Medium",
        "triggerEmergency": False,
        "specialist": "General Physician",
        "remedies": [
            "Sit comfortably and avoid strenuous exertion.",
            "Drink water in small sips and rest.",
            "Monitor temperature and pulse."
        ],
        "precautions": [
            "Do not ignore worsening pain.",
            "Avoid self-medication."
        ],
        "visual_findings": "Visual evaluation unavailable in offline fallback mode.",
        "guidance": "Please consult a healthcare professional promptly for evaluation."
    }