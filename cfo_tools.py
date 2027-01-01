from datetime import date
from typing import Optional

from dateutil.relativedelta import relativedelta
from sqlalchemy import func
from sqlalchemy.orm import Session

from models import Expense, LineItem


def _safe_date(raw: str) -> Optional[date]:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def _month_bounds(year_month: str) -> tuple[Optional[date], Optional[date]]:
    """Convert 'YYYY-MM' into (month_start, next_month_start)."""
    if not year_month:
        return None, None
    raw = str(year_month).strip()
    try:
        parts = raw.split("-")
        year, month = int(parts[0]), int(parts[1])
        start = date(year, month, 1)
        return start, start + relativedelta(months=1)
    except (IndexError, ValueError):
        return None, None


def make_cfo_tools(db: Session, user_id: int):
    """Build SQL-grounded CFO tool functions scoped strictly to user_id."""

    def get_category_totals(date_from: str = "", date_to: str = "") -> dict:
        """Return exact total spend and invoice count grouped by expense category. Optional date format: YYYY-MM-DD."""
        q = db.query(
            Expense.expense_category,
            func.count(Expense.id),
            func.sum(Expense.grand_total),
        ).filter(Expense.user_id == user_id)

        dt_from = _safe_date(date_from)
        dt_to = _safe_date(date_to)
        if date_from and not dt_from:
            return {"error": f"Invalid date_from '{date_from}'. Use YYYY-MM-DD."}
        if date_to and not dt_to:
            return {"error": f"Invalid date_to '{date_to}'. Use YYYY-MM-DD."}
        if dt_from:
            q = q.filter(Expense.invoice_date >= dt_from)
        if dt_to:
            q = q.filter(Expense.invoice_date <= dt_to)

        rows = (
            q.group_by(Expense.expense_category)
            .order_by(func.sum(Expense.grand_total).desc())
            .all()
        )
        categories = [
            {
                "category": c or "Uncategorized",
                "count": int(cnt),
                "total": round(float(s or 0), 2),
            }
            for c, cnt, s in rows
        ]
        grand_sum = round(sum(item["total"] for item in categories), 2)
        return {
            "grand_total": grand_sum,
            "categories": categories,
        }

    def get_tax_summary(year_month: str = "") -> dict:
        """Return exact total tax, CGST, SGST, IGST, sales tax, and electricity duty. Optional year_month format: YYYY-MM."""
        q = db.query(Expense).filter(Expense.user_id == user_id)
        if year_month:
            start, end = _month_bounds(year_month)
            if not start:
                return {"error": f"Invalid year_month '{year_month}'. Use YYYY-MM."}
            q = q.filter(Expense.invoice_date >= start, Expense.invoice_date < end)

        exps = q.all()
        return {
            "invoices_counted": len(exps),
            "total_tax": round(sum(float(e.total_tax_amount or 0) for e in exps), 2),
            "cgst": round(sum(float(e.cgst_amount or 0) for e in exps), 2),
            "sgst": round(sum(float(e.sgst_amount or 0) for e in exps), 2),
            "igst": round(sum(float(e.igst_amount or 0) for e in exps), 2),
            "sales_tax": round(sum(float(e.sales_tax_amount or 0) for e in exps), 2),
            "vat": round(sum(float(e.vat_amount or 0) for e in exps), 2),
            "cess": round(sum(float(e.tax_cess_amount or 0) for e in exps), 2),
            "electricity_duty": round(
                sum(
                    float(
                        ((e.raw_payload or {}).get("tax_breakdown") or {}).get("electricity_duty_amount")
                        or 0
                    )
                    for e in exps
                ),
                2,
            ),
        }

    def search_expenses(
        vendor: str = "",
        category: str = "",
        min_amount: float = 0.0,
        limit: int = 10,
    ) -> dict:
        """Find matching expenses and return their receipt_url (/receipts/{id}) for direct links."""
        safe_limit = max(1, min(int(limit or 10), 20))
        q = db.query(Expense).filter(Expense.user_id == user_id)
        if vendor:
            q = q.filter(Expense.vendor_name.ilike(f"%{vendor}%"))
        if category:
            q = q.filter(Expense.expense_category.ilike(f"%{category}%"))
        if min_amount and min_amount > 0:
            q = q.filter(Expense.grand_total >= min_amount)

        rows = q.order_by(Expense.grand_total.desc()).limit(safe_limit).all()
        return {
            "count": len(rows),
            "matches": [
                {
                    "id": e.id,
                    "vendor": e.vendor_name or "Unknown Vendor",
                    "date": e.invoice_date.isoformat() if e.invoice_date else None,
                    "due_date": e.due_date.isoformat() if e.due_date else None,
                    "category": e.expense_category or "General",
                    "amount": round(float(e.grand_total or 0), 2),
                    "tax": round(float(e.total_tax_amount or 0), 2),
                    "status": e.validation_status,
                    "receipt_url": f"/receipts/{e.receipt_id}" if e.receipt_id else None,
                }
                for e in rows
            ],
        }

    def find_top_items(vendor: str = "", limit: int = 10) -> dict:
        """Return the most expensive or frequently purchased line items across invoices."""
        safe_limit = max(1, min(int(limit or 10), 20))
        q = (
            db.query(
                LineItem.description,
                func.count(LineItem.id),
                func.sum(LineItem.total_item_amount),
                func.avg(LineItem.unit_price),
            )
            .join(Expense, Expense.id == LineItem.expense_id)
            .filter(LineItem.user_id == user_id, LineItem.description.isnot(None))
        )
        if vendor:
            q = q.filter(Expense.vendor_name.ilike(f"%{vendor}%"))

        rows = (
            q.group_by(LineItem.description)
            .order_by(func.sum(LineItem.total_item_amount).desc())
            .limit(safe_limit)
            .all()
        )
        return {
            "items": [
                {
                    "item": d,
                    "purchases": int(c),
                    "total_spend": round(float(s or 0), 2),
                    "avg_unit_price": round(float(a), 2) if a is not None else None,
                }
                for d, c, s, a in rows
            ]
        }

    def get_monthly_spend(months: int = 12) -> dict:
        """Return exact monthly total spending for the user's ledger (ordered chronologically)."""
        safe_months = max(1, min(int(months or 12), 60))
        rows = (
            db.query(Expense.invoice_date, Expense.grand_total)
            .filter(Expense.user_id == user_id, Expense.invoice_date.isnot(None))
            .all()
        )
        totals: dict[str, float] = {}
        for inv_dt, amt in rows:
            key = inv_dt.strftime("%Y-%m")
            totals[key] = totals.get(key, 0.0) + float(amt or 0)

        ordered = sorted(totals.items())[-safe_months:]
        return {
            "months": [
                {"month": m, "total": round(v, 2)}
                for m, v in ordered
            ]
        }

    return [
        get_category_totals,
        get_tax_summary,
        search_expenses,
        find_top_items,
        get_monthly_spend,
    ]
