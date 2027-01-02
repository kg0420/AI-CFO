"""Real-time Personal UPI Transaction Tracker for aiCFO.

Designed for direct ingestion from the companion Kotlin Android app
(NotificationListenerService for GPay/PhonePe/Paytm/BHIM + BroadcastReceiver
for bank SMS), with:
  - Per-user hashed webhook API keys (X-API-Key)
  - Privacy-first OTP / promo / balance-only filtering
  - Fast regex parser for Indian bank SMS & UPI notifications (+ optional Gemini fallback)
  - Cross-source deduplication (UTR + ±5 min amount/direction window)
  - Past-1-Month default analytics, filtering, and vendor payment share
  - In-process asyncio SSE pub/sub broker for real-time browser updates
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
import re
import secrets
from typing import Any, Optional

from google import genai
from google.genai import types
from sqlalchemy import func
from sqlalchemy.orm import Session

from models import UpiApiKey, UpiTransaction, User

# ============================================================
# CONSTANTS & IN-PROCESS REAL-TIME SSE BROKER
# ============================================================

UPI_CATEGORIES = [
    "Food & Dining",
    "Groceries",
    "Travel & Fuel",
    "Utilities & Bills",
    "Shopping",
    "Subscriptions",
    "Healthcare",
    "Education",
    "Rent & Housing",
    "Transfers",
    "Income / Received",
    "General",
]

NOISE_PATTERNS = re.compile(
    r"\b("
    r"otp|one[\s-]?time[\s-]?password|verification\s+code|login\s+code|"
    r"cvv|atm\s+pin|upi\s+pin|mpin|secret\s+code|passcode|"
    r"do\s+not\s+share|never\s+share|pre[\s-]?approved|cashback\s+offer|"
    r"discount\s+code|win\s+up\s+to|loan\s+offer|credit\s+card\s+limit"
    r")\b",
    flags=re.IGNORECASE,
)

TXN_ACTION_PATTERNS = re.compile(
    r"\b("
    r"debited|credited|sent|paid|received|deposited|withdrawn|got|"
    r"spent|transferred|refund(?:ed)?|added|payment\s+of|you\s+paid|"
    r"paid\s+to|paid\s+you|sent\s+you|to\s+you|received\s+from|money\s+received"
    r")\b",
    flags=re.IGNORECASE,
)

FAILED_PATTERNS = re.compile(
    r"\b(failed|declined|unsuccessful|reversed|cancelled|canceled)\b",
    flags=re.IGNORECASE,
)

PENDING_PATTERNS = re.compile(
    r"\b(pending|processing|initiated|in\s+progress)\b",
    flags=re.IGNORECASE,
)

CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("Food & Dining", ("zomato", "swiggy", "dominos", "mcdonald", "kfc", "starbucks", "cafe", "coffee", "chai", "restaurant", "bakery", "burger", "pizza", "food", "eat", "dine")),
    ("Groceries", ("dmart", "d-mart", "blinkit", "zepto", "instamart", "bigbasket", "bbnow", "jiomart", "reliance fresh", "supermarket", "grocery", "kirana", "milk", "dairy", "vegetable")),
    ("Travel & Fuel", ("uber", "ola", "rapido", "irctc", "indigo", "air india", "makemytrip", "redbus", "metro", "petrol", "diesel", "hpcl", "bpcl", "iocl", "shell", "fuel", "fastag", "toll", "auto")),
    ("Utilities & Bills", ("torrent", "bescom", "tata power", "adani", "msedcl", "electricity", "gas", "water bill", "jio", "airtel", "vodafone", "vi ", "bsnl", "broadband", "wifi", "recharge", "postpaid", "bill")),
    ("Shopping", ("amazon", "flipkart", "myntra", "ajio", "meesho", "nykaa", "zudio", "westside", "decathlon", "croma", "ikea", "apple", "store", "mart", "fashion")),
    ("Subscriptions", ("netflix", "spotify", "prime", "hotstar", "youtube", "icloud", "google one", "chatgpt", "openai", "notion", "github", "subscription")),
    ("Healthcare", ("apollo", "pharmeasy", "1mg", "medplus", "hospital", "clinic", "pharmacy", "medical", "doctor", "diagnostic", "lab", "health")),
    ("Education", ("college", "school", "tuition", "university", "udemy", "coursera", "book", "stationery", "exam", "fees")),
    ("Rent & Housing", ("rent", "landlord", "nobroker", "society", "maintenance", "broker", "deposit")),
]

GEMINI_UPI_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "is_transaction": {"type": "BOOLEAN"},
        "direction": {"type": "STRING", "nullable": True},
        "amount": {"type": "NUMBER", "nullable": True},
        "counterparty_name": {"type": "STRING", "nullable": True},
        "counterparty_vpa": {"type": "STRING", "nullable": True},
        "utr_ref": {"type": "STRING", "nullable": True},
        "bank_or_app": {"type": "STRING", "nullable": True},
        "status": {"type": "STRING", "nullable": True},
    },
    "required": [
        "is_transaction",
        "direction",
        "amount",
        "counterparty_name",
        "counterparty_vpa",
        "utr_ref",
        "bank_or_app",
        "status",
    ],
}

# Per-user asyncio queues for live SSE updates
_sse_subscribers: dict[int, set[asyncio.Queue]] = {}


def subscribe_user_stream(user_id: int) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    _sse_subscribers.setdefault(user_id, set()).add(q)
    return q


def unsubscribe_user_stream(user_id: int, q: asyncio.Queue) -> None:
    subs = _sse_subscribers.get(user_id)
    if not subs:
        return
    subs.discard(q)
    if not subs:
        _sse_subscribers.pop(user_id, None)


def publish_user_event(user_id: int, event_type: str, payload: dict[str, Any]) -> None:
    subs = list(_sse_subscribers.get(user_id, ()))
    if not subs:
        return
    message = {"event": event_type, "data": payload}
    for q in subs:
        try:
            q.put_nowait(message)
        except asyncio.QueueFull:
            pass


# ============================================================
# HELPER FUNCTIONS
# ============================================================

def _get_user(db: Session, username: str) -> Optional[User]:
    if not username:
        return None
    return db.query(User).filter(func.lower(User.username) == str(username).strip().lower()).first()


def _hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.strip().encode("utf-8")).hexdigest()


def _to_utc(dt: Optional[datetime]) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_iso_datetime(raw: Optional[str]) -> datetime:
    if not raw or not str(raw).strip():
        return datetime.now(timezone.utc)
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return _to_utc(datetime.fromisoformat(text))
    except ValueError:
        pass
    # Epoch ms or seconds
    if re.fullmatch(r"\d{10,13}", text):
        val = int(text)
        if len(text) == 13:
            val = val / 1000.0
        return datetime.fromtimestamp(val, tz=timezone.utc)
    return datetime.now(timezone.utc)


def _clean_money(raw: str) -> Optional[Decimal]:
    cleaned = re.sub(r"[,₹\s]|rs\.?|inr", "", str(raw or ""), flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    try:
        dec = Decimal(cleaned).quantize(Decimal("0.01"))
        if dec <= 0 or dec > Decimal("100000000"):
            return None
        return dec
    except (InvalidOperation, ValueError):
        return None


def _clean_counterparty(raw: str) -> str:
    s = re.sub(r"\s+", " ", str(raw or "")).strip(" .,-:;/\\|")
    # Strip trailing filler tokens often glued after merchant name
    s = re.sub(
        r"\s+(on|via|ref|utr|upi|avl|avail|bal|balance|not\s+you|if\s+not|call|info|txn|using|through|for|dated|dt)\b.*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip(" .,-:;/\\|")
    s = re.sub(r"^(?:mr|ms|mrs|shri|smt|dr)\.?\s+", "", s, flags=re.IGNORECASE).strip()
    return s[:120] if s else "Unknown Counterparty"


def _infer_category(counterparty: str, direction: str, text: str = "") -> str:
    if direction == "RECEIVED":
        return "Income / Received"
    hay = f"{counterparty} {text}".lower()
    for cat, words in CATEGORY_KEYWORDS:
        if any(w in hay for w in words):
            return cat
    return "General"


def _infer_bank_or_app(sender: str, text: str) -> Optional[str]:
    hay = f"{sender} {text}".lower()
    mapping = [
        ("google pay", "Google Pay"),
        ("gpay", "Google Pay"),
        ("com.google.android.apps.nbu.paisa.user", "Google Pay"),
        ("phonepe", "PhonePe"),
        ("com.phonepe.app", "PhonePe"),
        ("paytm", "Paytm"),
        ("net.one97.paytm", "Paytm"),
        ("bhim", "BHIM"),
        ("hdfc", "HDFC Bank"),
        ("sbi", "SBI"),
        ("icici", "ICICI Bank"),
        ("axis", "Axis Bank"),
        ("kotak", "Kotak Bank"),
        ("pnb", "PNB"),
        ("bob", "Bank of Baroda"),
        ("baroda", "Bank of Baroda"),
        ("canara", "Canara Bank"),
        ("indusind", "IndusInd Bank"),
        ("yes bank", "Yes Bank"),
        ("idfc", "IDFC First Bank"),
        ("federal", "Federal Bank"),
        ("union bank", "Union Bank"),
    ]
    for needle, label in mapping:
        if needle in hay:
            return label
    clean_sender = re.sub(r"[^A-Za-z0-9.\- ]", "", str(sender or "")).strip()
    return clean_sender[:64] if clean_sender else None


def _compute_dedupe_key(
    direction: str,
    amount: Decimal,
    utr_ref: Optional[str],
    txn_dt: datetime,
    counterparty: str,
) -> str:
    if utr_ref:
        base = f"utr:{utr_ref.strip().upper()}:{direction}:{amount}"
    else:
        bucket = int(txn_dt.timestamp() // 300)  # 5-minute window
        cp = re.sub(r"[^a-z0-9]", "", counterparty.lower())[:24]
        base = f"win:{direction}:{amount}:{bucket}:{cp}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


# ============================================================
# API KEY MANAGEMENT
# ============================================================

def create_api_key(username: str, label: str, db: Session) -> dict[str, Any]:
    user = _get_user(db, username)
    if not user:
        raise ValueError("User not found.")
    raw_token = f"aicfo_upi_{secrets.token_urlsafe(24)}"
    key_row = UpiApiKey(
        user_id=user.id,
        label=(label or "Android Companion").strip()[:100],
        key_prefix=raw_token[:16],
        key_hash=_hash_key(raw_token),
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )
    db.add(key_row)
    db.commit()
    db.refresh(key_row)
    return {
        "id": key_row.id,
        "label": key_row.label,
        "key_prefix": key_row.key_prefix,
        "raw_key": raw_token,  # Shown ONCE on creation
        "created_at": _to_utc(key_row.created_at).isoformat(),
    }


def list_api_keys(username: str, db: Session) -> list[dict[str, Any]]:
    user = _get_user(db, username)
    if not user:
        return []
    rows = (
        db.query(UpiApiKey)
        .filter(UpiApiKey.user_id == user.id)
        .order_by(UpiApiKey.created_at.desc())
        .all()
    )
    return [
        {
            "id": r.id,
            "label": r.label,
            "key_prefix": r.key_prefix,
            "is_active": bool(r.is_active),
            "last_used_at": _to_utc(r.last_used_at).isoformat() if r.last_used_at else None,
            "created_at": _to_utc(r.created_at).isoformat() if r.created_at else None,
        }
        for r in rows
    ]


def revoke_api_key(username: str, key_id: int, db: Session) -> bool:
    user = _get_user(db, username)
    if not user:
        return False
    row = (
        db.query(UpiApiKey)
        .filter(UpiApiKey.id == key_id, UpiApiKey.user_id == user.id)
        .first()
    )
    if not row:
        return False
    row.is_active = False
    db.commit()
    return True


def resolve_user_by_api_key(raw_key: Optional[str], db: Session) -> Optional[User]:
    if not raw_key or not raw_key.strip():
        return None
    digest = _hash_key(raw_key)
    key_row = (
        db.query(UpiApiKey)
        .filter(UpiApiKey.key_hash == digest, UpiApiKey.is_active.is_(True))
        .first()
    )
    if not key_row:
        return None
    key_row.last_used_at = datetime.now(timezone.utc)
    db.commit()
    return db.query(User).filter(User.id == key_row.user_id).first()


# ============================================================
# PRIVACY-FIRST SMS / NOTIFICATION PARSER
# ============================================================

def _parse_with_regex(sender: str, text: str) -> Optional[dict[str, Any]]:
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    if not raw:
        return None

    # 1. Privacy filter: drop OTPs / pins / promos immediately
    if NOISE_PATTERNS.search(raw):
        return {"skip": True, "reason": "noise_or_otp"}

    # 2. Must look like a transaction event
    if not TXN_ACTION_PATTERNS.search(raw):
        return {"skip": True, "reason": "not_transaction"}

    # 3. Amount extraction (ignore "Avl Bal Rs.xxx" by stripping balance clause first)
    amt_scan_text = re.sub(
        r"\b(avl|avail(?:able)?|curr(?:ent)?|total)?\s*bal(?:ance)?\s*(?:is|:)?\s*(?:rs\.?|inr|₹)?\s*[\d,]+(?:\.\d{1,2})?",
        " ",
        raw,
        flags=re.IGNORECASE,
    )
    amt_match = re.search(
        r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)|([\d,]+(?:\.\d{1,2})?)\s*(?:inr|rs\.?)",
        amt_scan_text,
        flags=re.IGNORECASE,
    )
    if not amt_match:
        return None
    amount = _clean_money(amt_match.group(1) or amt_match.group(2))
    if amount is None:
        return None

    # 4. Direction (PAID vs RECEIVED) — check explicit GPay/PhonePe credit phrases FIRST!
    lower = raw.lower()
    explicit_recv = bool(
        re.search(
            r"\b("
            r"paid\s+you|sent\s+you|has\s+paid\s+you|has\s+sent\s+you|"
            r"you\s+received|you\s+got|you\s+have\s+received|money\s+received|"
            r"received\s+from|(?:sent|paid)\s+(?:rs\.?|inr|₹)?\s*[\d,]+(?:\.\d{1,2})?\s+to\s+you|"
            r"credited\s+to|credited\s+by|deposited|refund(?:ed)?\s+to|added\s+to|cashback\s+received"
            r")\b",
            lower,
        )
    )
    explicit_paid = bool(
        re.search(
            r"\b(you\s+paid|you\s+sent|paid\s+to|sent\s+to|debited\s+from|debited\s+by|debited\s+for|withdrawn|spent)\b",
            lower,
        )
    )

    if explicit_recv and not explicit_paid:
        direction = "RECEIVED"
    elif explicit_paid and not explicit_recv:
        direction = "PAID"
    else:
        paid_hit = bool(re.search(r"\b(debited|sent|paid|withdrawn|spent|payment\s+of)\b", lower))
        recv_hit = bool(re.search(r"\b(credited|received|deposited|refund(?:ed)?|got)\b", lower))
        if recv_hit and not paid_hit:
            direction = "RECEIVED"
        elif paid_hit and not recv_hit:
            direction = "PAID"
        elif recv_hit and paid_hit:
            m_p = re.search(r"\b(debited|sent|paid|withdrawn|spent)\b", lower)
            m_r = re.search(r"\b(credited|received|deposited|refund(?:ed)?|got)\b", lower)
            direction = "RECEIVED" if (m_r and m_p and m_r.start() < m_p.start()) else "PAID"
        else:
            return None

    # 5. Status
    if FAILED_PATTERNS.search(raw):
        status = "FAILED"
    elif PENDING_PATTERNS.search(raw):
        status = "PENDING"
    else:
        status = "SUCCESS"

    # 6. UTR / UPI Reference
    utr_ref: Optional[str] = None
    utr_match = re.search(
        r"(?:upi\s*ref(?:\s*no\.?)?|utr(?:\s*no\.?)?|ref(?:\s*no\.?|#|:|\.)?|rrn|txn\s*id)\s*[:#\-]?\s*([A-Za-z0-9]{8,22})",
        raw,
        flags=re.IGNORECASE,
    )
    if utr_match:
        utr_ref = utr_match.group(1).strip()
    else:
        # Common Indian UPI 12-digit reference format
        d12 = re.search(r"\b(\d{12})\b", raw)
        if d12:
            utr_ref = d12.group(1)

    # 7. UPI Handle / VPA (e.g., merchant@okaxis, rahul@ybl)
    vpa_match = re.search(r"\b([A-Za-z0-9._\-]{2,64}@[A-Za-z0-9]{2,32})\b", raw)
    vpa = vpa_match.group(1) if vpa_match else None

    # 8. Counterparty name extraction (strip leading app-name prefix like "Google Pay — ")
    cp_scan = re.sub(
        r"^(?:google\s+pay|gpay|phonepe|paytm|bhim|amazon\s+pay|cred|whatsapp\s+pay)\s*[—\-:|]+\s*",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()

    counterparty = ""
    if direction == "PAID":
        patterns = [
            r"\b(?:you\s+paid|paid\s+to|sent\s+to|transfer(?:red)?\s+to)\s+([A-Za-z0-9@._&\-\s]{2,50}?)(?=\s+(?:rs\.?|inr|₹|on|via|ref|utr|upi|from|for|in|a/c|acct|account)\b|[.,;\n]|$)",
            r"\b(?:to|at)\s+(?:vpa\s+)?([A-Za-z0-9@._&\-\s]{2,50}?)(?=\s+(?:on|via|ref|utr|upi|from|for|in|a/c|acct|account|rs\.?|inr|₹)\b|[.,;\n]|$)",
            r"\binfo[:\s]+(?:upi/)?(?:[A-Za-z0-9]+/)?([A-Za-z0-9@._&\-\s]{2,40}?)(?=[/.,;\n]|$)",
            r"\b(?:from|by)\s+(?:vpa\s+)?([A-Za-z0-9@._&\-\s]{2,50}?)(?=\s+(?:on|via|ref|utr|upi|to|for|in|a/c|acct|account|rs\.?|inr|₹)\b|[.,;\n]|$)",
        ]
    else:
        patterns = [
            # GPay/PhonePe credit: "Rahul Sharma paid you ₹500" / "Priya has sent you ₹250" / "Amit sent ₹100 to you"
            r"^([A-Za-z][A-Za-z0-9@._&\-\s]{1,45}?)\s+(?:has\s+)?(?:paid\s+you|sent\s+you|sent\s+(?:rs\.?|inr|₹)?\s*[\d,]+(?:\.\d{1,2})?\s+to\s+you|paid\s+(?:rs\.?|inr|₹)?\s*[\d,]+(?:\.\d{1,2})?\s+to\s+you)",
            r"\b(?:credited\s+by|received\s+from|paid\s+by|got\s+(?:rs\.?|inr|₹)?\s*[\d,]+(?:\.\d{1,2})?\s+from)\s+([A-Za-z0-9@._&\-\s]{2,50}?)(?=\s+(?:rs\.?|inr|₹|on|via|ref|utr|upi|from|for|in|a/c|acct|account)\b|[.,;\n]|$)",
            r"\b(?:from|by)\s+(?:vpa\s+)?([A-Za-z0-9@._&\-\s]{2,50}?)(?=\s+(?:on|via|ref|utr|upi|to|for|in|a/c|acct|account|rs\.?|inr|₹)\b|[.,;\n]|$)",
            r"\binfo[:\s]+(?:upi/)?(?:[A-Za-z0-9]+/)?([A-Za-z0-9@._&\-\s]{2,40}?)(?=[/.,;\n]|$)",
        ]

    skip_cp_words = {
        "unknown counterparty", "upi", "bank", "account", "a/c", "your", "you",
        "rs", "inr", "phonepe", "google pay", "gpay", "paytm", "bhim", "money",
    }
    for pat in patterns:
        for m in re.finditer(pat, cp_scan, flags=re.IGNORECASE):
            candidate = _clean_counterparty(m.group(1))
            if (
                candidate
                and candidate.lower() not in skip_cp_words
                and not re.fullmatch(r"[\d*xX]+", candidate)
                and not re.match(r"^(?:hdfc|sbi|icici|axis|kotak|pnb|bob|canara|indusind|idfc|federal|union)\b.*\b(?:bank|a/c|acct|account)\b", candidate, flags=re.IGNORECASE)
                and not re.match(r"^(?:a/c|acct|account|xx|x+)\b", candidate, flags=re.IGNORECASE)
            ):
                counterparty = candidate
                break
        if counterparty:
            break

    if not counterparty and vpa:
        counterparty = _clean_counterparty(vpa.split("@")[0].replace(".", " ").replace("_", " ").title())
    if not counterparty:
        # Handle "You paid Swiggy ₹320" where name precedes currency
        m_pre = re.search(r"\bpaid\s+([A-Za-z][A-Za-z0-9&\-\s]{1,35}?)\s+(?:rs\.?|inr|₹)", raw, flags=re.IGNORECASE)
        if m_pre:
            counterparty = _clean_counterparty(m_pre.group(1))
    if not counterparty:
        counterparty = "Unknown Counterparty"

    bank_or_app = _infer_bank_or_app(sender, raw)
    return {
        "skip": False,
        "direction": direction,
        "amount": amount,
        "counterparty_name": counterparty,
        "counterparty_vpa": vpa,
        "utr_ref": utr_ref,
        "bank_or_app": bank_or_app,
        "status": status,
        "category": _infer_category(counterparty, direction, raw),
        "parser": "regex",
    }


def _parse_with_gemini_fallback(sender: str, text: str) -> Optional[dict[str, Any]]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    model_name = os.environ.get("GEMINI_CHAT_MODEL", "gemini-2.5-flash-lite")
    try:
        client = genai.Client(api_key=api_key)
        prompt = (
            "Extract UPI/bank transaction details from this Indian bank SMS or app notification.\n"
            "Rules:\n"
            "- If it is an OTP, promo, login alert, or balance-only message, set is_transaction=false.\n"
            "- direction: 'PAID' for money sent/debited/spent, 'RECEIVED' for money received/credited/refund.\n"
            "- amount: positive number only (exclude account balance).\n"
            "- status: 'SUCCESS', 'PENDING', or 'FAILED'.\n"
            "- Return valid JSON only.\n\n"
            f"Sender: {sender}\nMessage: {text}"
        )
        resp = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0,
                response_mime_type="application/json",
                response_schema=GEMINI_UPI_SCHEMA,
            ),
        )
        if not resp or not resp.text:
            return None
        payload = json.loads(resp.text.strip())
        if not payload.get("is_transaction"):
            return {"skip": True, "reason": "gemini_non_transaction"}
        amt = _clean_money(str(payload.get("amount") or ""))
        if amt is None:
            return None
        direction = "RECEIVED" if str(payload.get("direction") or "").upper() == "RECEIVED" else "PAID"
        cp = _clean_counterparty(str(payload.get("counterparty_name") or ""))
        vpa = str(payload.get("counterparty_vpa") or "").strip()[:255] or None
        utr = str(payload.get("utr_ref") or "").strip()[:128] or None
        status_raw = str(payload.get("status") or "SUCCESS").upper()
        status = status_raw if status_raw in {"SUCCESS", "PENDING", "FAILED"} else "SUCCESS"
        return {
            "skip": False,
            "direction": direction,
            "amount": amt,
            "counterparty_name": cp,
            "counterparty_vpa": vpa,
            "utr_ref": utr,
            "bank_or_app": str(payload.get("bank_or_app") or "").strip()[:128] or _infer_bank_or_app(sender, text),
            "status": status,
            "category": _infer_category(cp, direction, text),
            "parser": "gemini",
        }
    except Exception:
        return None


def parse_upi_message(sender: str, text: str, use_gemini_fallback: bool = True) -> dict[str, Any]:
    """Parse raw SMS or notification text safely, filtering out OTPs and promos."""
    if not text or not str(text).strip():
        return {"skip": True, "reason": "empty"}
    if NOISE_PATTERNS.search(str(text)):
        return {"skip": True, "reason": "noise_or_otp"}

    parsed = _parse_with_regex(sender, text)
    if parsed is not None:
        return parsed

    if use_gemini_fallback:
        gem = _parse_with_gemini_fallback(sender, text)
        if gem is not None:
            return gem

    return {"skip": True, "reason": "unrecognized_format"}


# ============================================================
# SERIALIZATION, INGESTION & DEDUPLICATION
# ============================================================

def serialize_upi_txn(t: UpiTransaction) -> dict[str, Any]:
    dt = _to_utc(t.txn_datetime)
    return {
        "id": t.id,
        "txn_datetime": dt.isoformat(),
        "date": dt.strftime("%Y-%m-%d"),
        "time": dt.strftime("%H:%M"),
        "direction": t.direction,
        "amount": round(float(t.amount or 0), 2),
        "counterparty_name": t.counterparty_name,
        "counterparty_vpa": t.counterparty_vpa,
        "utr_ref": t.utr_ref,
        "bank_or_app": t.bank_or_app,
        "category": t.category,
        "status": t.status,
        "source": t.source,
        "note": t.note,
    }


def ingest_upi_message(
    user: User,
    text: str,
    db: Session,
    sender: str = "",
    source: str = "android_sms",
    received_at: Optional[str] = None,
    use_gemini_fallback: bool = True,
    publish_sse: bool = True,
) -> dict[str, Any]:
    """Parse, deduplicate, persist, and broadcast a single UPI SMS/notification."""
    parsed = parse_upi_message(sender=sender, text=text, use_gemini_fallback=use_gemini_fallback)
    if parsed.get("skip"):
        return {"status": "ignored", "reason": parsed.get("reason", "ignored")}

    txn_dt = _parse_iso_datetime(received_at)
    direction = parsed["direction"]
    amount: Decimal = parsed["amount"]
    cp = parsed["counterparty_name"]
    vpa = parsed.get("counterparty_vpa")
    utr = parsed.get("utr_ref")
    bank_or_app = parsed.get("bank_or_app")
    txn_status = parsed.get("status", "SUCCESS")
    category = parsed.get("category", "General")

    dedupe_key = _compute_dedupe_key(direction, amount, utr, txn_dt, cp)

    # 1. Exact dedupe_key match
    existing = (
        db.query(UpiTransaction)
        .filter(UpiTransaction.user_id == user.id, UpiTransaction.dedupe_key == dedupe_key)
        .first()
    )
    if existing:
        return {"status": "duplicate", "transaction": serialize_upi_txn(existing)}

    # 2. Cross-source dedupe (SMS + GPay notification arriving within ±5 min for same amount & direction)
    win_start = txn_dt - timedelta(minutes=5)
    win_end = txn_dt + timedelta(minutes=5)
    near_matches = (
        db.query(UpiTransaction)
        .filter(
            UpiTransaction.user_id == user.id,
            UpiTransaction.direction == direction,
            UpiTransaction.amount == amount,
            UpiTransaction.txn_datetime >= win_start,
            UpiTransaction.txn_datetime <= win_end,
        )
        .all()
    )
    for cand in near_matches:
        # Different explicit UTRs mean two distinct payments of the same amount
        if utr and cand.utr_ref and utr.upper() != cand.utr_ref.upper():
            continue
        # Enrich existing record if new message carries missing metadata
        changed = False
        if utr and not cand.utr_ref:
            cand.utr_ref = utr
            changed = True
        if vpa and not cand.counterparty_vpa:
            cand.counterparty_vpa = vpa
            changed = True
        if cp != "Unknown Counterparty" and cand.counterparty_name == "Unknown Counterparty":
            cand.counterparty_name = cp
            cand.category = _infer_category(cp, direction)
            changed = True
        if changed:
            db.commit()
            db.refresh(cand)
        return {"status": "duplicate", "enriched": changed, "transaction": serialize_upi_txn(cand)}

    row = UpiTransaction(
        user_id=user.id,
        txn_datetime=txn_dt,
        direction=direction,
        amount=amount,
        counterparty_name=cp,
        counterparty_vpa=vpa,
        utr_ref=utr,
        bank_or_app=bank_or_app,
        category=category,
        status=txn_status,
        source=(source or "android_sms")[:32],
        dedupe_key=dedupe_key,
        note=None,
        created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    data = serialize_upi_txn(row)
    if publish_sse:
        publish_user_event(user.id, "upi_transaction", data)

    return {
        "status": "created",
        "parser": parsed.get("parser", "regex"),
        "transaction": data,
    }


def create_manual_upi_transaction(
    username: str,
    db: Session,
    direction: str,
    amount: float,
    counterparty_name: str,
    counterparty_vpa: Optional[str] = None,
    category: Optional[str] = None,
    status: str = "SUCCESS",
    utr_ref: Optional[str] = None,
    txn_datetime: Optional[str] = None,
    note: Optional[str] = None,
) -> dict[str, Any]:
    user = _get_user(db, username)
    if not user:
        raise ValueError("User not found.")

    amt = _clean_money(str(amount))
    if amt is None:
        raise ValueError("Amount must be greater than 0.")
    dir_clean = "RECEIVED" if str(direction).upper() == "RECEIVED" else "PAID"
    st_clean = str(status or "SUCCESS").upper()
    if st_clean not in {"SUCCESS", "PENDING", "FAILED"}:
        st_clean = "SUCCESS"
    cp = _clean_counterparty(counterparty_name)
    dt = _parse_iso_datetime(txn_datetime)
    utr = (utr_ref or "").strip()[:128] or None
    cat = (category or "").strip() or _infer_category(cp, dir_clean)
    dedupe_key = hashlib.sha256(f"manual:{secrets.token_hex(12)}".encode("utf-8")).hexdigest()

    row = UpiTransaction(
        user_id=user.id,
        txn_datetime=dt,
        direction=dir_clean,
        amount=amt,
        counterparty_name=cp,
        counterparty_vpa=(counterparty_vpa or "").strip()[:255] or None,
        utr_ref=utr,
        bank_or_app="Manual Entry",
        category=cat,
        status=st_clean,
        source="manual",
        dedupe_key=dedupe_key,
        note=(note or "").strip()[:512] or None,
        created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    data = serialize_upi_txn(row)
    publish_user_event(user.id, "upi_transaction", data)
    return data


def update_upi_transaction(
    username: str,
    txn_id: int,
    payload: dict[str, Any],
    db: Session,
) -> Optional[dict[str, Any]]:
    user = _get_user(db, username)
    if not user:
        return None
    row = (
        db.query(UpiTransaction)
        .filter(UpiTransaction.id == txn_id, UpiTransaction.user_id == user.id)
        .first()
    )
    if not row:
        return None
    if "category" in payload and payload["category"]:
        row.category = str(payload["category"]).strip()[:100]
    if "counterparty_name" in payload and payload["counterparty_name"]:
        row.counterparty_name = _clean_counterparty(str(payload["counterparty_name"]))
    if "note" in payload:
        row.note = str(payload["note"] or "").strip()[:512] or None
    if "status" in payload and str(payload["status"]).upper() in {"SUCCESS", "PENDING", "FAILED"}:
        row.status = str(payload["status"]).upper()
    db.commit()
    db.refresh(row)
    data = serialize_upi_txn(row)
    publish_user_event(user.id, "upi_updated", data)
    return data


def delete_upi_transaction(username: str, txn_id: int, db: Session) -> bool:
    user = _get_user(db, username)
    if not user:
        return False
    row = (
        db.query(UpiTransaction)
        .filter(UpiTransaction.id == txn_id, UpiTransaction.user_id == user.id)
        .first()
    )
    if not row:
        return False
    db.delete(row)
    db.commit()
    publish_user_event(user.id, "upi_deleted", {"id": txn_id})
    return True


# ============================================================
# PAST-1-MONTH DEFAULT ANALYTICS & VENDOR SHARE
# ============================================================

def get_upi_dashboard_data(
    username: str,
    db: Session,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    direction: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    search: Optional[str] = None,
    min_amount: Optional[float] = None,
    max_amount: Optional[float] = None,
) -> dict[str, Any]:
    """Query filtered UPI transactions & compute charts (defaults to past 1 month / 30 days)."""
    today = date.today()
    default_from = today - timedelta(days=29)  # inclusive 30-day window = past 1 month

    try:
        start_dt_date = date.fromisoformat(str(date_from).strip()[:10]) if date_from else default_from
    except ValueError:
        start_dt_date = default_from
    try:
        end_dt_date = date.fromisoformat(str(date_to).strip()[:10]) if date_to else today
    except ValueError:
        end_dt_date = today

    if start_dt_date > end_dt_date:
        start_dt_date, end_dt_date = end_dt_date, start_dt_date

    user = _get_user(db, username)
    if not user:
        return {
            "filters": {"date_from": start_dt_date.isoformat(), "date_to": end_dt_date.isoformat()},
            "kpis": {},
            "daily_series": [],
            "vendor_share": [],
            "payer_share": [],
            "category_share": [],
            "transactions": [],
            "categories": UPI_CATEGORIES,
        }

    range_start = datetime(start_dt_date.year, start_dt_date.month, start_dt_date.day, 0, 0, 0, tzinfo=timezone.utc)
    range_end = datetime(end_dt_date.year, end_dt_date.month, end_dt_date.day, 23, 59, 59, 999999, tzinfo=timezone.utc)

    q = db.query(UpiTransaction).filter(
        UpiTransaction.user_id == user.id,
        UpiTransaction.txn_datetime >= range_start,
        UpiTransaction.txn_datetime <= range_end,
    )

    dir_norm = (direction or "").strip().upper()
    if dir_norm in {"PAID", "RECEIVED"}:
        q = q.filter(UpiTransaction.direction == dir_norm)

    cat_norm = (category or "").strip()
    if cat_norm and cat_norm.lower() != "all":
        q = q.filter(UpiTransaction.category == cat_norm)

    st_norm = (status or "").strip().upper()
    if st_norm in {"SUCCESS", "PENDING", "FAILED"}:
        q = q.filter(UpiTransaction.status == st_norm)

    if search and search.strip():
        like = f"%{search.strip()}%"
        q = q.filter(
            (UpiTransaction.counterparty_name.ilike(like))
            | (UpiTransaction.counterparty_vpa.ilike(like))
            | (UpiTransaction.utr_ref.ilike(like))
            | (UpiTransaction.bank_or_app.ilike(like))
        )

    if min_amount is not None and min_amount > 0:
        q = q.filter(UpiTransaction.amount >= Decimal(str(min_amount)))
    if max_amount is not None and max_amount > 0:
        q = q.filter(UpiTransaction.amount <= Decimal(str(max_amount)))

    rows = q.order_by(UpiTransaction.txn_datetime.desc(), UpiTransaction.id.desc()).all()
    serialized = [serialize_upi_txn(r) for r in rows]

    # Aggregates (exclude FAILED from financial totals while still listing them in the ledger)
    valid_rows = [r for r in serialized if r["status"] != "FAILED"]
    total_received = round(sum(r["amount"] for r in valid_rows if r["direction"] == "RECEIVED"), 2)
    total_paid = round(sum(r["amount"] for r in valid_rows if r["direction"] == "PAID"), 2)
    net_flow = round(total_received - total_paid, 2)

    # Daily time series across the selected range (capped at 366 days to stay snappy)
    span_days = min((end_dt_date - start_dt_date).days + 1, 366)
    daily_map: dict[str, dict[str, float]] = {}
    for i in range(span_days):
        d = (start_dt_date + timedelta(days=i)).isoformat()
        daily_map[d] = {"paid": 0.0, "received": 0.0}
    for r in valid_rows:
        bucket = daily_map.setdefault(r["date"], {"paid": 0.0, "received": 0.0})
        if r["direction"] == "RECEIVED":
            bucket["received"] = round(bucket["received"] + r["amount"], 2)
        else:
            bucket["paid"] = round(bucket["paid"] + r["amount"], 2)
    daily_series = [
        {"date": d, "paid": vals["paid"], "received": vals["received"]}
        for d, vals in sorted(daily_map.items())
    ]

    # Vendor Payment Share (PAID)
    vendor_totals: dict[str, dict[str, Any]] = {}
    payer_totals: dict[str, dict[str, Any]] = {}
    cat_totals: dict[str, float] = {}

    for r in valid_rows:
        cp = r["counterparty_name"] or "Unknown Counterparty"
        cp_key = re.sub(r"\s+", " ", cp.lower()).strip()
        if r["direction"] == "PAID":
            item = vendor_totals.setdefault(cp_key, {"name": cp.title() if cp.isupper() else cp, "amount": 0.0, "count": 0})
            item["amount"] = round(item["amount"] + r["amount"], 2)
            item["count"] += 1
            cat = r["category"] or "General"
            cat_totals[cat] = round(cat_totals.get(cat, 0.0) + r["amount"], 2)
        else:
            item = payer_totals.setdefault(cp_key, {"name": cp.title() if cp.isupper() else cp, "amount": 0.0, "count": 0})
            item["amount"] = round(item["amount"] + r["amount"], 2)
            item["count"] += 1

    vendor_share = sorted(vendor_totals.values(), key=lambda x: x["amount"], reverse=True)
    for v in vendor_share:
        v["share_pct"] = round((v["amount"] / total_paid * 100), 1) if total_paid > 0 else 0.0

    payer_share = sorted(payer_totals.values(), key=lambda x: x["amount"], reverse=True)
    for p in payer_share:
        p["share_pct"] = round((p["amount"] / total_received * 100), 1) if total_received > 0 else 0.0

    category_share = [
        {
            "category": k,
            "amount": v,
            "share_pct": round((v / total_paid * 100), 1) if total_paid > 0 else 0.0,
        }
        for k, v in sorted(cat_totals.items(), key=lambda x: x[1], reverse=True)
    ]

    top_vendor = vendor_share[0] if vendor_share else None

    return {
        "filters": {
            "date_from": start_dt_date.isoformat(),
            "date_to": end_dt_date.isoformat(),
            "direction": dir_norm or "ALL",
            "category": cat_norm or "ALL",
            "status": st_norm or "ALL",
            "search": search or "",
            "min_amount": min_amount,
            "max_amount": max_amount,
        },
        "kpis": {
            "total_received": total_received,
            "total_paid": total_paid,
            "net_flow": net_flow,
            "txn_count": len(serialized),
            "paid_count": sum(1 for r in valid_rows if r["direction"] == "PAID"),
            "received_count": sum(1 for r in valid_rows if r["direction"] == "RECEIVED"),
            "top_vendor_name": top_vendor["name"] if top_vendor else "—",
            "top_vendor_share_pct": top_vendor["share_pct"] if top_vendor else 0.0,
            "top_vendor_amount": top_vendor["amount"] if top_vendor else 0.0,
        },
        "daily_series": daily_series,
        "vendor_share": vendor_share[:15],
        "payer_share": payer_share[:15],
        "category_share": category_share,
        "transactions": serialized,
        "categories": UPI_CATEGORIES,
    }
