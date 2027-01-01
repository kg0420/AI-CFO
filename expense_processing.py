from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import re
from pathlib import Path
from typing import Optional
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from database import SessionLocal
from models import Expense, LineItem, ProcessingBatch, Receipt, User

# ============================================================
# STORAGE CONFIGURATION (kept for file path helpers / receipts)
# ============================================================
DATA_ROOT = Path("data")
USERS_ROOT = DATA_ROOT / "users"

DATA_ROOT.mkdir(parents=True, exist_ok=True)
USERS_ROOT.mkdir(parents=True, exist_ok=True)


# ============================================================
# USER PATH & DB HELPERS
# ============================================================
def sanitize_username(username: str) -> str:
    """Convert username into a filesystem-safe directory name."""
    if not username:
        return "unknown_user"
    safe_username = re.sub(r"[^a-zA-Z0-9_-]", "_", str(username))
    return safe_username or "unknown_user"


def get_user_directory(username: str) -> Path:
    """Return the permanent storage directory for a user (used for receipt files)."""
    user_directory = USERS_ROOT / sanitize_username(username)
    user_directory.mkdir(parents=True, exist_ok=True)
    return user_directory


def get_user_expense_path(username: str) -> Path:
    """Legacy JSON path retained for migration tooling."""
    return get_user_directory(username) / "expenses.json"


def _get_user(db: Session, username: str) -> Optional[User]:
    if not username:
        return None
    return db.query(User).filter(func.lower(User.username) == str(username).strip().lower()).first()


def _to_decimal(value, places: int = 2) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        dec = Decimal(str(value))
        if dec.is_nan() or dec.is_infinite():
            return None
        quant = Decimal("1").scaleb(-places)
        return dec.quantize(quant)
    except (InvalidOperation, ValueError, TypeError):
        return None


def _to_float(value) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _parse_date(value) -> Optional[date]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if raw in {"-", "Unknown Date", "null", "None"}:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def normalize_description(text: Optional[str]) -> Optional[str]:
    """Normalize line item descriptions for recurring price tracking."""
    if not text:
        return None
    cleaned = re.sub(r"[^a-z0-9\s]", " ", str(text).lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:512] if cleaned else None


def compute_expense_key(data: dict) -> Optional[str]:
    """Compute a deterministic dedup key that fits within Expense.expense_key."""
    meta = data.get("document_metadata") or {}
    seller = data.get("seller_details") or {}
    merchant = data.get("merchant_info") or {}
    totals = data.get("financial_totals") or {}
    payment = data.get("payment_details") or {}

    vendor = re.sub(r"\s+", " ", str(
        seller.get("vendor_name")
        or merchant.get("name")
        or seller.get("platform_or_marketplace")
        or ""
    )).strip().lower()
    doc_id = re.sub(r"\s+", " ", str(
        meta.get("invoice_number")
        or meta.get("order_number")
        or payment.get("payment_transaction_id")
        or ""
    )).strip().lower()
    inv_date = str(meta.get("invoice_date") or merchant.get("date") or "").strip().lower()
    grand_total = _to_decimal(totals.get("grand_total"))

    if not any([vendor, doc_id, inv_date, grand_total is not None]):
        return None
    parts = (vendor, doc_id, inv_date, str(grand_total) if grand_total is not None else "")
    raw_key = "|".join(parts)
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


# ============================================================
# SERIALIZATION (DB MODEL <-> LEGACY DICT SHAPE)
# ============================================================
def expense_to_dict(exp: Expense, username: Optional[str] = None) -> dict:
    """Convert an Expense ORM object (with line_items) to the dict shape used by reports/graphs/chat."""
    raw = exp.raw_payload if isinstance(exp.raw_payload, dict) else {}
    raw_meta = raw.get("document_metadata") or {}
    raw_seller = raw.get("seller_details") or {}
    raw_payment = raw.get("payment_details") or {}
    raw_validation = raw.get("validation") or {}

    date_str = exp.invoice_date.isoformat() if exp.invoice_date else (raw_meta.get("invoice_date") or None)
    due_str = exp.due_date.isoformat() if exp.due_date else raw_meta.get("due_date")
    grand_total = _to_float(exp.grand_total)
    subtotal = _to_float(exp.subtotal)
    total_tax = _to_float(exp.total_tax_amount)

    line_items = [
        {
            "id": item.id,
            "item_id_or_sku": item.sku,
            "description": item.description,
            "item_description": item.description,
            "item_name": item.description,
            "hsn_sac_code": item.hsn_sac_code,
            "quantity": _to_float(item.quantity),
            "unit_price": _to_float(item.unit_price),
            "price": _to_float(item.unit_price) if item.unit_price is not None else _to_float(item.total_item_amount),
            "discount_amount": _to_float(item.discount_amount),
            "taxable_value": _to_float(item.taxable_value),
            "tax_percentage": item.tax_percentage,
            "tax_amount": _to_float(item.tax_amount),
            "total_item_amount": _to_float(item.total_item_amount),
        }
        for item in (exp.line_items or [])
    ]

    result = {
        "id": exp.id,
        "user_id": username or (exp.user.username if exp.user else None),
        "batch_id": exp.batch_id,
        "receipt_id": exp.receipt_id,
        "receipt_original_filename": (
            exp.receipt.original_filename
            if exp.receipt
            else raw.get("receipt_original_filename")
        ),
        "receipt_mime_type": exp.receipt.mime_type if exp.receipt else None,
        "source_file": raw.get("source_file"),
        "data_source": exp.data_source,
        "document_hash": exp.document_hash,
        "document_metadata": {
            **raw_meta,
            "invoice_number": exp.invoice_number,
            "invoice_date": date_str,
            "due_date": due_str,
            "expense_category": exp.expense_category,
            "currency_code": exp.currency_code or "INR",
        },
        "seller_details": {
            **raw_seller,
            "vendor_name": exp.vendor_name,
            "platform_or_marketplace": raw_seller.get("platform_or_marketplace") or exp.vendor_name,
            "tax_id_gstin": exp.vendor_gstin,
        },
        "buyer_details": raw.get("buyer_details") or {},
        "merchant_info": {
            "name": exp.vendor_name,
            "date": date_str,
        },
        "category": exp.expense_category,
        "financial_totals": {
            "gross_amount_pre_discount": (raw.get("financial_totals") or {}).get("gross_amount_pre_discount"),
            "total_discount_amount": _to_float(exp.discount_amount),
            "taxable_amount_subtotal": subtotal if subtotal is not None else 0.0,
            "total_tax_amount": total_tax if total_tax is not None else 0.0,
            "tax": total_tax if total_tax is not None else 0.0,
            "shipping_and_handling_charges": _to_float(exp.shipping_charges),
            "other_charges": _to_float(exp.other_charges),
            "grand_total": grand_total if grand_total is not None else 0.0,
            "amount_paid": _to_float(exp.amount_paid),
            "balance_due": _to_float(exp.balance_due),
        },
        "tax_breakdown": {
            "cgst_amount": _to_float(exp.cgst_amount),
            "sgst_amount": _to_float(exp.sgst_amount),
            "igst_amount": _to_float(exp.igst_amount),
            "vat_amount": _to_float(exp.vat_amount),
            "sales_tax_amount": _to_float(exp.sales_tax_amount),
            "tax_cess_amount": _to_float(exp.tax_cess_amount),
            "electricity_duty_amount": _to_float((raw.get("tax_breakdown") or {}).get("electricity_duty_amount")),
        },
        "payment_details": {
            **raw_payment,
            "payment_method": exp.payment_method,
            "payment_transaction_id": exp.payment_transaction_id,
        },
        "line_items": line_items,
        "validation": {
            **raw_validation,
            "status": exp.validation_status or "UNKNOWN",
            "line_items_difference": _to_float(exp.line_items_diff),
            "accounting_difference": _to_float(exp.accounting_diff),
            "tax_difference": _to_float(exp.tax_diff),
        },
        "raw_ocr_text_reference": exp.raw_ocr_text,
        "reviewed_at": exp.reviewed_at.isoformat() if exp.reviewed_at else None,
        "created_at": exp.created_at.isoformat() if exp.created_at else None,
    }
    return result


def build_expense_model(
    data: dict,
    user_id: int,
    batch_id: Optional[str] = None,
    receipt_id: Optional[str] = None,
) -> Expense:
    """Build an Expense ORM instance (plus LineItem children) from an extracted/manual dict."""
    meta = data.get("document_metadata") or {}
    seller = data.get("seller_details") or {}
    merchant = data.get("merchant_info") or {}
    totals = data.get("financial_totals") or {}
    taxes = data.get("tax_breakdown") or {}
    payment = data.get("payment_details") or {}
    validation = data.get("validation") or {}

    vendor_name = (
        seller.get("vendor_name")
        or merchant.get("name")
        or seller.get("platform_or_marketplace")
        or None
    )
    if vendor_name:
        vendor_name = str(vendor_name)[:255]

    expense_category = (
        meta.get("expense_category")
        or data.get("category")
        or "General"
    )
    currency_code = str(meta.get("currency_code") or "INR").strip().upper()[:3] or "INR"

    exp_id = str(data.get("id") or uuid.uuid4().hex[:12])[:64]

    expense = Expense(
        id=exp_id,
        user_id=user_id,
        batch_id=batch_id,
        receipt_id=receipt_id,
        data_source=str(data.get("data_source") or "ai_ocr")[:32],
        document_hash=str(data["document_hash"])[:64] if data.get("document_hash") else None,
        expense_key=compute_expense_key(data),
        vendor_name=vendor_name,
        invoice_number=str(meta["invoice_number"])[:128] if meta.get("invoice_number") else None,
        invoice_date=_parse_date(meta.get("invoice_date") or merchant.get("date")),
        due_date=_parse_date(meta.get("due_date")),
        expense_category=str(expense_category)[:100] if expense_category else None,
        currency_code=currency_code,
        subtotal=_to_decimal(totals.get("taxable_amount_subtotal")),
        discount_amount=_to_decimal(totals.get("total_discount_amount")),
        total_tax_amount=_to_decimal(totals.get("total_tax_amount") if totals.get("total_tax_amount") is not None else totals.get("tax")),
        shipping_charges=_to_decimal(totals.get("shipping_and_handling_charges")),
        other_charges=_to_decimal(totals.get("other_charges")),
        grand_total=_to_decimal(totals.get("grand_total")),
        amount_paid=_to_decimal(totals.get("amount_paid")),
        balance_due=_to_decimal(totals.get("balance_due")),
        cgst_amount=_to_decimal(taxes.get("cgst_amount")),
        sgst_amount=_to_decimal(taxes.get("sgst_amount")),
        igst_amount=_to_decimal(taxes.get("igst_amount")),
        vat_amount=_to_decimal(taxes.get("vat_amount")),
        sales_tax_amount=_to_decimal(taxes.get("sales_tax_amount")),
        tax_cess_amount=_to_decimal(taxes.get("tax_cess_amount")),
        vendor_gstin=str(seller["tax_id_gstin"])[:32] if seller.get("tax_id_gstin") else None,
        payment_method=str(payment["payment_method"])[:64] if payment.get("payment_method") else None,
        payment_transaction_id=str(payment["payment_transaction_id"])[:128] if payment.get("payment_transaction_id") else None,
        validation_status=str(validation.get("status") or "UNKNOWN")[:32],
        line_items_diff=_to_decimal(validation.get("line_items_difference")),
        accounting_diff=_to_decimal(validation.get("accounting_difference")),
        tax_diff=_to_decimal(validation.get("tax_difference")),
        raw_ocr_text=data.get("raw_ocr_text_reference"),
        raw_payload=data,
    )

    for raw_item in (data.get("line_items") or []):
        if not isinstance(raw_item, dict):
            continue
        desc = raw_item.get("description") or raw_item.get("item_description") or raw_item.get("item_name")
        expense.line_items.append(
            LineItem(
                user_id=user_id,
                sku=str(raw_item["item_id_or_sku"])[:128] if raw_item.get("item_id_or_sku") else None,
                description=str(desc) if desc is not None else None,
                normalized_description=normalize_description(desc),
                hsn_sac_code=str(raw_item["hsn_sac_code"])[:32] if raw_item.get("hsn_sac_code") else None,
                quantity=_to_decimal(raw_item.get("quantity"), places=4),
                unit_price=_to_decimal(
                    raw_item.get("unit_price") if raw_item.get("unit_price") is not None else raw_item.get("price"),
                    places=4,
                ),
                discount_amount=_to_decimal(raw_item.get("discount_amount")),
                taxable_value=_to_decimal(raw_item.get("taxable_value")),
                tax_percentage=_to_float(raw_item.get("tax_percentage")),
                tax_amount=_to_decimal(raw_item.get("tax_amount")),
                total_item_amount=_to_decimal(
                    raw_item.get("total_item_amount") if raw_item.get("total_item_amount") is not None else raw_item.get("price")
                ),
            )
        )

    return expense


# ============================================================
# LOAD USER EXPENSES
# ============================================================
def load_all_expenses(username: str, db: Optional[Session] = None) -> list:
    """Load ONLY the expenses belonging to the specified user."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return []

        rows = (
            session.query(Expense)
            .options(selectinload(Expense.line_items), selectinload(Expense.receipt))
            .filter(Expense.user_id == user.id)
            .order_by(Expense.created_at.asc(), Expense.id.asc())
            .all()
        )
        return [expense_to_dict(row, username=user.username) for row in rows]
    finally:
        if owns_session:
            session.close()


# ============================================================
# UPDATE / DELETE USER EXPENSE
# ============================================================
def update_user_expense(
    username: str,
    expense_id: str,
    updates: dict,
    db: Optional[Session] = None,
) -> bool:
    """Update merchant, date, category, or amount for a specific expense."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return False

        target = (
            session.query(Expense)
            .filter(Expense.id == expense_id, Expense.user_id == user.id)
            .first()
        )
        if not target:
            return False

        if "merchant" in updates and updates["merchant"] is not None:
            target.vendor_name = str(updates["merchant"]).strip()[:255]
        if "date" in updates and updates["date"] is not None:
            target.invoice_date = _parse_date(updates["date"])
        if "category" in updates and updates["category"] is not None:
            target.expense_category = str(updates["category"]).strip()[:100]
        if "amount" in updates:
            amt = _to_decimal(updates["amount"])
            if amt is not None:
                target.grand_total = amt

        # Recompute dedup key and validation diffs so audit status stays accurate
        session.flush()
        serialized = expense_to_dict(target, username=user.username)
        validation = recalculate_validation(serialized)
        target.expense_key = compute_expense_key(serialized)
        target.line_items_diff = _to_decimal(validation.get("line_items_difference"))
        target.accounting_diff = _to_decimal(validation.get("accounting_difference"))
        target.tax_diff = _to_decimal(validation.get("tax_difference"))
        target.validation_status = validation["status"]

        raw_payload = dict(target.raw_payload) if isinstance(target.raw_payload, dict) else {}
        raw_payload["validation"] = validation
        target.raw_payload = raw_payload
        target.updated_at = datetime.now(timezone.utc)
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def delete_user_expense(
    username: str,
    expense_id: str,
    db: Optional[Session] = None,
) -> bool:
    """Remove a specific expense (and its line items) from the user's ledger."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return False

        target = (
            session.query(Expense)
            .filter(Expense.id == expense_id, Expense.user_id == user.id)
            .first()
        )
        if not target:
            return False

        session.delete(target)
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


# ============================================================
# SAVE USER EXPENSES
# ============================================================
def save_expenses(
    new_expenses: list,
    db: Optional[Session] = None,
    batch_id: Optional[str] = None,
    skip_duplicates: bool = True,
) -> list:
    """Persist expenses into SQLAlchemy. Returns list of actually saved expense dicts."""
    if not new_expenses:
        return []

    owns_session = db is None
    session = db or SessionLocal()
    saved_dicts = []
    try:
        expenses_by_user: dict[str, list[dict]] = {}
        for expense in new_expenses:
            if not isinstance(expense, dict):
                continue
            username = expense.get("user_id") or expense.get("user")
            if not username:
                print("⚠️ Expense skipped: No user identifier.")
                continue
            expenses_by_user.setdefault(str(username), []).append(expense)

        for username, user_expenses in expenses_by_user.items():
            user = _get_user(session, username)
            if not user:
                print(f"⚠️ Expense skipped: Unknown user '{username}'.")
                continue

            existing_ids = {
                r[0] for r in session.query(Expense.id).filter(Expense.user_id == user.id).all()
            }
            existing_hashes = {
                r[0]
                for r in session.query(Expense.document_hash)
                .filter(Expense.user_id == user.id, Expense.document_hash.isnot(None))
                .all()
            }
            existing_keys = {
                r[0]
                for r in session.query(Expense.expense_key)
                .filter(Expense.user_id == user.id, Expense.expense_key.isnot(None))
                .all()
            }
            valid_receipt_ids = {
                r[0] for r in session.query(Receipt.id).filter(Receipt.user_id == user.id).all()
            }
            valid_batch_id = None
            if batch_id:
                exists_batch = (
                    session.query(ProcessingBatch.id)
                    .filter(ProcessingBatch.id == batch_id, ProcessingBatch.user_id == user.id)
                    .first()
                )
                valid_batch_id = batch_id if exists_batch else None

            added_count = 0
            for data in user_expenses:
                if not data.get("id"):
                    data["id"] = uuid.uuid4().hex[:12]

                exp_id = str(data["id"])[:64]
                doc_hash = str(data["document_hash"])[:64] if data.get("document_hash") else None
                sem_key = compute_expense_key(data)

                if exp_id in existing_ids:
                    continue
                if skip_duplicates and (
                    (doc_hash and doc_hash in existing_hashes)
                    or (sem_key and sem_key in existing_keys)
                ):
                    print(f"⚠️ Duplicate expense skipped for user '{username}': {exp_id}")
                    continue

                raw_receipt_id = data.get("receipt_id")
                receipt_id = raw_receipt_id if raw_receipt_id in valid_receipt_ids else None

                exp_model = build_expense_model(
                    data=data,
                    user_id=user.id,
                    batch_id=valid_batch_id,
                    receipt_id=receipt_id,
                )
                session.add(exp_model)
                existing_ids.add(exp_id)
                if doc_hash:
                    existing_hashes.add(doc_hash)
                if sem_key:
                    existing_keys.add(sem_key)
                saved_dicts.append(data)
                added_count += 1

            print(f"💾 Saved {added_count} expense(s) to DB for user '{user.username}'")

        session.commit()
        return saved_dicts
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


# ============================================================
# MANUAL EXPENSE
# ============================================================
def format_manual_entry(
    merchant: str,
    date: str,
    total: float,
    category: str,
    description: Optional[str],
) -> dict:
    """Standardize manual input to match the AI OCR output structure."""
    desc = description if description else f"{category} Expense"
    entry_date = date or datetime.today().strftime("%Y-%m-%d")

    return {
        "id": uuid.uuid4().hex[:12],
        "data_source": "manual_entry",
        "document_metadata": {
            "document_type": "manual_entry",
            "invoice_number": None,
            "invoice_date": entry_date,
            "expense_category": category,
            "currency_code": "INR",
        },
        "seller_details": {
            "vendor_name": merchant,
            "platform_or_marketplace": merchant,
        },
        "merchant_info": {
            "name": merchant,
            "date": entry_date,
        },
        "financial_totals": {
            "grand_total": total,
            "taxable_amount_subtotal": total,
            "total_tax_amount": 0.0,
            "tax": 0.0,
        },
        "category": category,
        "validation": {
            "status": "VALID",
        },
        "line_items": [
            {
                "item_name": desc,
                "description": desc,
                "item_description": desc,
                "price": total,
                "quantity": 1,
                "total_item_amount": total,
            }
        ],
    }


# ============================================================
# HUMAN-IN-THE-LOOP REVIEW QUEUE HELPERS
# ============================================================
REVIEW_PENDING_STATUSES = ("REVIEW_REQUIRED", "UNKNOWN")


def recalculate_validation(data: dict) -> dict:
    """Pure-Python discount-aware validation matching financial_processor.validate_financial_data."""
    totals = data.get("financial_totals") or {}
    taxes = data.get("tax_breakdown") or {}
    items = data.get("line_items") or []

    def _num(v):
        dec = _to_decimal(v)
        return float(dec) if dec is not None else None

    grand_total = _num(totals.get("grand_total"))
    subtotal = _num(totals.get("taxable_amount_subtotal"))
    total_tax = _num(totals.get("total_tax_amount"))
    shipping = _num(totals.get("shipping_and_handling_charges")) or 0.0
    other = _num(totals.get("other_charges")) or 0.0
    discount = _num(totals.get("total_discount_amount")) or 0.0

    valid_lines = [_num(i.get("total_item_amount")) for i in items if isinstance(i, dict) and _num(i.get("total_item_amount")) is not None]
    line_items_total = round(sum(valid_lines), 2)

    tax_keys = ["cgst_amount", "sgst_amount", "igst_amount", "vat_amount", "sales_tax_amount", "tax_cess_amount", "electricity_duty_amount"]
    tax_values = [_num(taxes.get(k)) or 0.0 for k in tax_keys]
    tax_breakdown_total = round(sum(tax_values), 2)

    if subtotal is not None:
        acc_post_discount = round(subtotal + (total_tax or 0.0) + shipping + other, 2)
        acc_pre_discount = round(subtotal - discount + (total_tax or 0.0) + shipping + other, 2)
        if grand_total is not None:
            accounting_total = (
                acc_pre_discount
                if abs(grand_total - acc_pre_discount) < abs(grand_total - acc_post_discount)
                else acc_post_discount
            )
        else:
            accounting_total = acc_post_discount
    else:
        accounting_total = None

    line_diff = round(grand_total - line_items_total, 2) if grand_total is not None else None
    acc_diff = round(grand_total - accounting_total, 2) if grand_total is not None and accounting_total is not None else None
    tax_diff = round(total_tax - tax_breakdown_total, 2) if total_tax is not None else None

    checks = []
    if grand_total is not None and len(valid_lines) > 0:
        matches_grand = abs(line_diff or 0) <= 0.05
        matches_subtotal = abs(round((subtotal or 0.0) - line_items_total, 2)) <= 0.05 if subtotal is not None else False
        checks.append(matches_grand or matches_subtotal)
    if acc_diff is not None:
        checks.append(abs(acc_diff) <= 0.05)
    if total_tax is not None and any(tax_values):
        checks.append(abs(tax_diff or 0) <= 0.05)

    status = "UNKNOWN" if not checks else ("VALID" if all(checks) else "REVIEW_REQUIRED")
    return {
        "status": status,
        "line_items_count": len(items),
        "valid_line_items": len(valid_lines),
        "line_items_total": line_items_total,
        "grand_total": grand_total,
        "line_items_difference": line_diff,
        "accounting_total": accounting_total,
        "accounting_difference": acc_diff,
        "tax_breakdown_total": tax_breakdown_total,
        "tax_difference": tax_diff,
    }


def get_review_count(username: str, db: Optional[Session] = None) -> int:
    """Count pending expenses requiring human review for a user."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return 0
        return (
            session.query(func.count(Expense.id))
            .filter(
                Expense.user_id == user.id,
                Expense.validation_status.in_(REVIEW_PENDING_STATUSES),
            )
            .scalar()
            or 0
        )
    finally:
        if owns_session:
            session.close()


def get_review_queue(
    username: str,
    status_filter: Optional[str] = None,
    db: Optional[Session] = None,
) -> list:
    """Return expenses requiring review (or filtered by status), newest first."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return []

        query = (
            session.query(Expense)
            .options(selectinload(Expense.line_items), selectinload(Expense.receipt))
            .filter(Expense.user_id == user.id)
        )
        if status_filter and status_filter.upper() in {"REVIEW_REQUIRED", "UNKNOWN", "VALID", "VERIFIED"}:
            query = query.filter(Expense.validation_status == status_filter.upper())
        else:
            query = query.filter(Expense.validation_status.in_(REVIEW_PENDING_STATUSES))

        rows = query.order_by(Expense.created_at.desc(), Expense.id.desc()).all()
        return [expense_to_dict(row, username=user.username) for row in rows]
    finally:
        if owns_session:
            session.close()


def save_expense_review(
    username: str,
    expense_id: str,
    payload: dict,
    db: Optional[Session] = None,
) -> Optional[dict]:
    """Update extracted fields + line items, recalculate validation diffs, and optionally mark VERIFIED."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return None

        target = (
            session.query(Expense)
            .options(selectinload(Expense.line_items), selectinload(Expense.receipt))
            .filter(Expense.id == expense_id, Expense.user_id == user.id)
            .first()
        )
        if not target:
            return None

        # Header metadata
        if "vendor_name" in payload:
            v = str(payload.get("vendor_name") or "").strip()
            target.vendor_name = v[:255] if v else None
        if "invoice_number" in payload:
            inv = str(payload.get("invoice_number") or "").strip()
            target.invoice_number = inv[:128] if inv else None
        if "invoice_date" in payload:
            target.invoice_date = _parse_date(payload.get("invoice_date"))
        if "due_date" in payload:
            target.due_date = _parse_date(payload.get("due_date"))
        if "expense_category" in payload:
            cat = str(payload.get("expense_category") or "").strip()
            target.expense_category = cat[:100] if cat else "Miscellaneous"
        if "currency_code" in payload:
            cur = str(payload.get("currency_code") or "INR").strip().upper()[:3]
            target.currency_code = cur or "INR"
        if "vendor_gstin" in payload:
            gst = str(payload.get("vendor_gstin") or "").strip()
            target.vendor_gstin = gst[:32] if gst else None
        if "payment_method" in payload:
            pm = str(payload.get("payment_method") or "").strip()
            target.payment_method = pm[:64] if pm else None

        # Financial totals
        money_fields = {
            "subtotal": "subtotal",
            "discount_amount": "discount_amount",
            "total_tax_amount": "total_tax_amount",
            "shipping_charges": "shipping_charges",
            "other_charges": "other_charges",
            "grand_total": "grand_total",
            "amount_paid": "amount_paid",
            "balance_due": "balance_due",
            "cgst_amount": "cgst_amount",
            "sgst_amount": "sgst_amount",
            "igst_amount": "igst_amount",
            "vat_amount": "vat_amount",
            "sales_tax_amount": "sales_tax_amount",
            "tax_cess_amount": "tax_cess_amount",
        }
        for key, attr in money_fields.items():
            if key in payload:
                setattr(target, attr, _to_decimal(payload.get(key)))

        # Replace line items if provided
        if isinstance(payload.get("line_items"), list):
            target.line_items.clear()
            session.flush()
            for raw_item in payload["line_items"]:
                if not isinstance(raw_item, dict):
                    continue
                desc = (raw_item.get("description") or "").strip()
                qty = _to_decimal(raw_item.get("quantity"), places=4)
                unit_p = _to_decimal(raw_item.get("unit_price"), places=4)
                line_total = _to_decimal(raw_item.get("total_item_amount"))
                # Skip completely empty placeholder rows
                if not desc and qty is None and unit_p is None and line_total is None:
                    continue
                sku_raw = str(raw_item.get("sku") or raw_item.get("item_id_or_sku") or "").strip()
                hsn_raw = str(raw_item.get("hsn_sac_code") or "").strip()
                target.line_items.append(
                    LineItem(
                        user_id=user.id,
                        sku=sku_raw[:128] if sku_raw else None,
                        description=desc or None,
                        normalized_description=normalize_description(desc),
                        hsn_sac_code=hsn_raw[:32] if hsn_raw else None,
                        quantity=qty,
                        unit_price=unit_p,
                        discount_amount=_to_decimal(raw_item.get("discount_amount")),
                        taxable_value=_to_decimal(raw_item.get("taxable_value")),
                        tax_percentage=_to_float(raw_item.get("tax_percentage")),
                        tax_amount=_to_decimal(raw_item.get("tax_amount")),
                        total_item_amount=line_total,
                    )
                )

        # Recalculate dedup key and validation diffs
        serialized = expense_to_dict(target, username=user.username)
        validation = recalculate_validation(serialized)
        target.expense_key = compute_expense_key(serialized)
        target.line_items_diff = _to_decimal(validation.get("line_items_difference"))
        target.accounting_diff = _to_decimal(validation.get("accounting_difference"))
        target.tax_diff = _to_decimal(validation.get("tax_difference"))

        mark_verified = bool(payload.get("mark_verified", False))
        if mark_verified:
            target.validation_status = "VERIFIED"
            target.reviewed_at = datetime.now(timezone.utc)
        else:
            target.validation_status = validation["status"]
            target.reviewed_at = None

        # Keep raw_payload validation snapshot in sync
        raw_payload = dict(target.raw_payload) if isinstance(target.raw_payload, dict) else {}
        validation["status"] = target.validation_status
        raw_payload["validation"] = validation
        target.raw_payload = raw_payload
        target.updated_at = datetime.now(timezone.utc)

        session.commit()
        session.refresh(target)
        return expense_to_dict(target, username=user.username)
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


# ============================================================
# PUBLIC API
# ============================================================
__all__ = [
    "load_all_expenses",
    "save_expenses",
    "update_user_expense",
    "delete_user_expense",
    "format_manual_entry",
    "expense_to_dict",
    "build_expense_model",
    "compute_expense_key",
    "normalize_description",
    "sanitize_username",
    "get_user_directory",
    "get_user_expense_path",
    "recalculate_validation",
    "get_review_count",
    "get_review_queue",
    "save_expense_review",
    "REVIEW_PENDING_STATUSES",
]
