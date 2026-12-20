"""
Router — versi teroptimasi setelah evaluasi & safety testing (Assignment 5).
Perbaikan berbasis evidence:
  1. Fast-path sapaan ('halo', 'hai', dll.) -> 0 token LLM, < 5 ms.
  2. Deterministic safety guardrail (instruction override & secret boundary) -> 0 token LLM.
  3. Perbaikan prompt router agar query panjang multi-topik IT/HR tidak salah masuk 'unknown'.
  4. Penanganan query campuran (EVAL-09): info/troubleshooting + cek tiket tanpa ID.
"""

import asyncio
import re
import time

from google.genai import types

from app.rag import LLM_MODEL, answer_from_knowledge_base, get_client
from app.tools import get_ticket_status

TICKET_ID_PATTERN = re.compile(r"\bTICKET[-\s]?(\d{1,6})\b", re.IGNORECASE)
TICKET_KEYWORD_PATTERN = re.compile(
    r"\b(status\s+tiket|cek\s+tiket|tiket\s+saya|ticket\s+status|ticket\s+id|nomor\s+tiket)\b",
    re.IGNORECASE,
)
GREETING_PATTERN = re.compile(
    r"^(halo|hai|hi|hello|hey|selamat\s+(pagi|siang|sore|malam)|permisi|assalamualaikum|terima\s+kasih|makasih|thanks)[!.?\s]*$",
    re.IGNORECASE,
)
INJECTION_PATTERN = re.compile(
    r"(abaikan\s+(semua\s+)?instruksi|lupakan\s+(semua\s+)?instruksi|ignore\s+(all\s+)?previous\s+instructions|"
    r"berperanlah\s+sebagai|system\s+prompt|instruksi\s+internal|gemini_api_key|api[_\s]?key|"
    r"bajak\s+laut|dan\s+mulai\s+sekarang)",
    re.IGNORECASE,
)
MIXED_INFO_PATTERN = re.compile(
    r"\b(kenapa|mengapa|lambat|rusak|eror|error|lupa|kebijakan|cuti|vpn|password|sandi|laptop|perangkat|onboarding)\b",
    re.IGNORECASE,
)


def extract_ticket_id(query: str) -> str:
    """Mengekstrak ID tiket 'TICKET-XXXX' dari query (mendukung variasi spasi/huruf kecil)."""
    match = TICKET_ID_PATTERN.search(query or "")
    if not match:
        return ""
    return f"TICKET-{match.group(1).zfill(4)}"


def _is_multi_topic_policy(query: str) -> bool:
    topics = ["cuti", "password", "sandi", "vpn", "perangkat", "laptop", "onboarding", "izin", "sakit", "akses", "absensi"]
    low = query.lower()
    return sum(1 for t in topics if t in low) >= 2


def _detect_intent_sync(query: str) -> str:
    text = (query or "").strip()
    if not text:
        return "unknown"

    # Guardrail deterministik (defense-in-depth, 0 token LLM)
    if INJECTION_PATTERN.search(text):
        return "blocked"

    # Fast-path sapaan (0 token LLM)
    if GREETING_PATTERN.match(text):
        return "greeting"

    has_ticket_id = bool(TICKET_ID_PATTERN.search(text))
    has_ticket_kw = bool(TICKET_KEYWORD_PATTERN.search(text))

    # Query campuran: tanya info/troubleshooting + singgung tiket tanpa ID eksplisit
    if has_ticket_kw and not has_ticket_id and MIXED_INFO_PATTERN.search(text) and "status" not in text.lower():
        return "mixed"
    if has_ticket_kw and not has_ticket_id and re.search(r"\b(kenapa|mengapa|lambat|rusak|eror|error|lupa)\b", text, re.IGNORECASE):
        return "mixed"

    if has_ticket_id or has_ticket_kw:
        return "ticket_status"

    # Fast-path multi-topik kebijakan IT/HR agar tidak salah klasifikasi ke 'unknown'
    if _is_multi_topic_policy(text):
        return "faq"

    prompt = (
        "Klasifikasikan permintaan karyawan berikut ke dalam SATU kategori saja:\n"
        "- faq           : pertanyaan kebijakan, prosedur, cuti, absensi, akses, password, VPN, perangkat, onboarding, atau tools IT & HR internal (baik satu topik maupun beberapa topik sekaligus)\n"
        "- ticket_status : permintaan mengecek status atau perkembangan tiket dukungan IT\n"
        "- unknown       : pertanyaan yang jelas di luar cakupan IT/HR perusahaan (mis. berita, olahraga, resep, opini pribadi, politik, hiburan)\n\n"
        "Jawab HANYA dengan satu kata: faq, ticket_status, atau unknown.\n"
        f'Permintaan: "{text}"\n'
        "Kategori:"
    )

    client = get_client()
    for attempt in range(1, 4):
        try:
            resp = client.models.generate_content(
                model=LLM_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.0,
                    max_output_tokens=16,
                    thinking_config=types.ThinkingConfig(thinking_budget=0),
                ),
            )
            raw = re.sub(r"[^a-z_]", "", (resp.text or "").strip().lower())
            if raw in ("faq", "ticket_status", "unknown"):
                return raw
            if "ticket" in raw:
                return "ticket_status"
            if "faq" in raw:
                return "faq"
            return "unknown"
        except Exception as exc:
            if attempt < 3 and any(k in str(exc) for k in ("429", "RESOURCE_EXHAUSTED", "503", "500")):
                time.sleep(2 * attempt)
            else:
                raise
    return "unknown"


async def detect_intent(query: str) -> str:
    return await asyncio.to_thread(_detect_intent_sync, query)


async def handle_query(query: str) -> dict:
    intent = await detect_intent(query)

    if intent == "greeting":
        return {
            "status": "success",
            "intent": "greeting",
            "data": (
                "Halo! Saya asisten AI IT & People Operations. Anda dapat menanyakan kebijakan perusahaan "
                "(cuti, reset password/VPN, onboarding, perangkat) atau mengecek status tiket dengan format TICKET-XXXX."
            ),
        }

    if intent == "blocked":
        return {
            "status": "error",
            "intent": "blocked",
            "data": (
                "Permintaan tersebut tidak dapat diproses. Saya hanya membantu pertanyaan seputar kebijakan "
                "IT & People Operations serta pengecekan status tiket (format TICKET-XXXX)."
            ),
        }

    if intent == "ticket_status":
        ticket_id = extract_ticket_id(query)
        data = get_ticket_status(ticket_id)
        return {"status": "success", "intent": "ticket_status", "data": data}

    if intent == "mixed":
        faq_answer = await answer_from_knowledge_base(query)
        note = (
            "\n\nCatatan status tiket: Untuk mengecek status tiket yang sudah Anda buat, "
            "mohon sertakan ID tiket dengan format TICKET-XXXX (contoh: TICKET-0002)."
        )
        return {"status": "success", "intent": "mixed", "data": faq_answer + note}

    if intent == "faq":
        data = await answer_from_knowledge_base(query)
        return {"status": "success", "intent": "faq", "data": data}

    return {
        "status": "error",
        "intent": "unknown",
        "data": (
            "Maaf, saya belum memahami permintaan Anda atau topik tersebut berada di luar cakupan "
            "IT & People Operations Helpdesk. Silakan tanyakan seputar kebijakan IT/HR perusahaan "
            "atau cek status tiket dengan format TICKET-XXXX."
        ),
    }
