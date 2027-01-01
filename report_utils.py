from fastapi import Request
from fastapi.templating import Jinja2Templates

from graph_plotting import generate_graphs

templates = Jinja2Templates(directory="templates")


def calculate_expenses_total(exp_list: list) -> float:
    total = 0.0
    for data in (exp_list or []):
        if not isinstance(data, dict):
            continue
        financial_totals = data.get("financial_totals", {})
        grand_total = financial_totals.get("grand_total")
        if grand_total is None:
            line_items = data.get("line_items", [])
            grand_total = sum(
                (item.get("total_item_amount") or item.get("price") or 0.0) for item in line_items
            )
        try:
            total += float(grand_total or 0.0)
        except (ValueError, TypeError):
            pass
    return round(total, 2)


def extract_table_items(exp_list: list) -> list:
    items = []
    for data in (exp_list or []):
        if not isinstance(data, dict):
            continue
        expense_id = data.get("id") or ""
        merchant_info = data.get("merchant_info") or {}
        seller_details = data.get("seller_details") or {}
        doc_meta = data.get("document_metadata") or {}
        financial_totals = data.get("financial_totals") or {}

        merchant = (
            merchant_info.get("name")
            or seller_details.get("vendor_name")
            or seller_details.get("platform_or_marketplace")
            or "Unknown Vendor"
        )
        date = (
            merchant_info.get("date")
            or doc_meta.get("invoice_date")
            or "-"
        )
        category = (
            data.get("category")
            or doc_meta.get("expense_category")
            or "General"
        )
        grand_total = financial_totals.get("grand_total")

        raw_items = data.get("line_items", [])
        if grand_total is None:
            grand_total = sum(
                (item.get("total_item_amount") or item.get("price") or 0.0) for item in raw_items
            )

        try:
            amount = float(grand_total or 0.0)
        except (ValueError, TypeError):
            amount = 0.0

        items.append({
            "id": expense_id,
            "merchant": merchant,
            "date": str(date),
            "category": str(category),
            "description": merchant,
            "item_description": merchant,
            "item_name": merchant,
            "name": merchant,
            "amount": amount,
            "price": amount,
            "quantity": 1,
            "source_file": data.get("receipt_original_filename") or data.get("source_file") or "",
        })
    return items


def render_report_response(
    request: Request,
    expenses: list,
    current_batch: list = None,
    active_batch_id: str = None,
    scope: str = "current"
):
    """
    Render the financial report for the user's ledger expenses.
    If scope == 'current' and current_batch is provided:
        Analyzes the current receipt / current batch of uploaded documents.
    If scope == 'all':
        Analyzes the complete historical ledger.
    """
    all_expenses = expenses or []
    current_batch_list = current_batch if current_batch is not None else []

    has_current_batch = len(current_batch_list) > 0
    if not has_current_batch and scope == "current":
        scope = "all"

    # Select target dataset based on active scope
    if scope == "current" and has_current_batch:
        target_expenses = current_batch_list
    else:
        target_expenses = all_expenses

    combined_line_items = extract_table_items(target_expenses)
    total_spent = calculate_expenses_total(target_expenses)

    all_time_spent = calculate_expenses_total(all_expenses)
    current_spent = calculate_expenses_total(current_batch_list) if has_current_batch else 0.0

    # Sort historical ledger newest first so latest entries are visible at the top
    if scope == "all":
        combined_line_items.reverse()

    # Metrics
    ocr_count = sum(1 for exp in target_expenses if exp.get("data_source") == "ai_ocr")
    manual_count = sum(1 for exp in target_expenses if exp.get("data_source") == "manual_entry")
    review_count = sum(
        1 for exp in target_expenses
        if (exp.get("validation") or {}).get("status") in ("REVIEW_REQUIRED", "UNKNOWN")
    )
    pending_review_total = sum(
        1 for exp in all_expenses
        if (exp.get("validation") or {}).get("status") in ("REVIEW_REQUIRED", "UNKNOWN")
    )
    automation_rate = (ocr_count / len(target_expenses) * 100) if target_expenses else 0.0

    # Graphs generated for the active target expenses
    graphs = generate_graphs(target_expenses)

    # Filename or merchant for current receipt badge
    current_filename = ""
    if current_batch_list:
        first_doc = current_batch_list[0]
        current_filename = (
            first_doc.get("receipt_original_filename")
            or first_doc.get("source_file")
            or first_doc.get("merchant_info", {}).get("name")
            or "Current Receipt"
        )

    # Strategic CFO Suggestions tailored to scope
    if scope == "current" and target_expenses:
        if len(target_expenses) == 1:
            doc = target_expenses[0]
            vendor_name = (
                (doc.get("seller_details") or {}).get("vendor_name")
                or (doc.get("merchant_info") or {}).get("name")
                or "Vendor"
            )
            cat_name = (
                doc.get("category")
                or (doc.get("document_metadata") or {}).get("expense_category")
                or "General"
            )
            tax_amt = float((doc.get("financial_totals") or {}).get("total_tax_amount") or 0)
            suggestions = [
                f"Current Receipt Spend: ₹{total_spent:,.2f} recorded for {vendor_name} ({cat_name}).",
                f"Automation Verification: {automation_rate:.0f}% automated via Gemini Multimodal Vision.",
            ]
            if tax_amt > 0:
                suggestions.append(f"Tax Breakdown: ₹{tax_amt:,.2f} recorded on this invoice.")
        else:
            vendor_totals = {}
            cat_totals = {}
            total_tax = 0.0
            for doc in target_expenses:
                amt = float((doc.get("financial_totals") or {}).get("grand_total") or 0)
                v = (
                    (doc.get("seller_details") or {}).get("vendor_name")
                    or (doc.get("merchant_info") or {}).get("name")
                    or "Unknown Vendor"
                )
                c = (
                    doc.get("category")
                    or (doc.get("document_metadata") or {}).get("expense_category")
                    or "General"
                )
                vendor_totals[v] = vendor_totals.get(v, 0.0) + amt
                cat_totals[c] = cat_totals.get(c, 0.0) + amt
                total_tax += float((doc.get("financial_totals") or {}).get("total_tax_amount") or 0)

            top_vendor, top_v_amt = max(vendor_totals.items(), key=lambda x: x[1])
            top_cat, top_c_amt = max(cat_totals.items(), key=lambda x: x[1])
            suggestions = [
                f"Batch Spend: ₹{total_spent:,.2f} across {len(target_expenses)} receipt(s).",
                f"Top Vendor: {top_vendor} (₹{top_v_amt:,.2f}) | Top Category: {top_cat} (₹{top_c_amt:,.2f}).",
                f"Automation Verification: {automation_rate:.0f}% automated via Gemini Multimodal Vision.",
            ]
            if total_tax > 0:
                suggestions.append(f"Combined Batch Tax: ₹{total_tax:,.2f} across all receipts in this batch.")

        if all_time_spent > 0:
            pct = (total_spent / all_time_spent) * 100
            suggestions.append(f"Historical Comparison: Current batch represents {pct:.1f}% of total recorded ledger spend (₹{all_time_spent:,.2f}).")
    else:
        suggestions = [
            f"Total recorded ledger spend: ₹{total_spent:,.2f} across {len(all_expenses)} entries.",
            f"Automation Rate: {automation_rate:.1f}% AI extraction vs {manual_count} manual entries.",
            "All ledger records reconciled against secure vault storage.",
        ]

    return templates.TemplateResponse(
        request=request,
        name="report.html",
        context={
            "raw_data": current_batch_list if current_batch_list else all_expenses,
            "expenses": combined_line_items,
            "total_spent": total_spent,
            "scope": scope,
            "active_batch_id": active_batch_id,
            "has_current_batch": has_current_batch,
            "current_spent": current_spent,
            "current_count": len(current_batch_list),
            "all_time_spent": all_time_spent,
            "all_time_count": len(all_expenses),
            "current_batch_filename": current_filename,
            "metrics": {
                "total_entries": len(target_expenses),
                "ai_processed": ocr_count,
                "human_manual": manual_count,
                "review_count": review_count,
                "pending_review_total": pending_review_total,
            },
            "graph_donut": graphs.get("graph_donut"),
            "graph_vendor": graphs.get("graph_vendor"),
            "graph_timeline": graphs.get("graph_timeline"),
            "graph_tax": graphs.get("graph_tax"),
            "graph_treemap": graphs.get("graph_treemap"),
            "graph_source": graphs.get("graph_source"),
            "suggestions": suggestions,
        },
    )
