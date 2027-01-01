from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from database import SessionLocal
from expense_processing import expense_to_dict
from models import Expense, ProcessingBatch, User


def _get_user(db: Session, username: str) -> Optional[User]:
    if not username:
        return None
    return db.query(User).filter(func.lower(User.username) == str(username).strip().lower()).first()


def _batch_to_dict(batch: ProcessingBatch, username: str) -> dict:
    """Serialize a ProcessingBatch with live counts/totals computed from linked Expense rows."""
    expenses = batch.expenses or []
    total_amount = 0.0
    for exp in expenses:
        if exp.grand_total is not None:
            try:
                total_amount += float(exp.grand_total)
            except (TypeError, ValueError):
                pass

    return {
        "batch_id": batch.id,
        "user_id": username,
        "processed_at": batch.processed_at.isoformat() if batch.processed_at else None,
        "invoice_count": len(expenses),
        "total_amount": round(total_amount, 2),
        "expenses": [expense_to_dict(exp, username=username) for exp in expenses],
    }


def load_processing_history(username: str, db: Optional[Session] = None) -> list:
    """Load all processing sessions for one user, newest first."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return []

        batches = (
            session.query(ProcessingBatch)
            .options(
                selectinload(ProcessingBatch.expenses).selectinload(Expense.line_items),
                selectinload(ProcessingBatch.expenses).selectinload(Expense.receipt),
            )
            .filter(ProcessingBatch.user_id == user.id)
            .order_by(ProcessingBatch.processed_at.desc())
            .all()
        )
        return [_batch_to_dict(batch, user.username) for batch in batches]
    finally:
        if owns_session:
            session.close()


def save_processing_batch(
    username: str,
    expenses: list,
    db: Optional[Session] = None,
) -> Optional[dict]:
    """Create a ProcessingBatch row and link matching Expense rows to it."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return None

        batch_id = uuid.uuid4().hex
        batch = ProcessingBatch(
            id=batch_id,
            user_id=user.id,
            processed_at=datetime.now(timezone.utc),
        )
        session.add(batch)
        session.flush()

        expense_ids = [
            str(e.get("id")) for e in (expenses or []) if isinstance(e, dict) and e.get("id")
        ]
        if expense_ids:
            rows = (
                session.query(Expense)
                .filter(Expense.user_id == user.id, Expense.id.in_(expense_ids))
                .all()
            )
            for row in rows:
                row.batch_id = batch.id

        session.commit()
        session.refresh(batch)

        refreshed = (
            session.query(ProcessingBatch)
            .options(
                selectinload(ProcessingBatch.expenses).selectinload(Expense.line_items),
                selectinload(ProcessingBatch.expenses).selectinload(Expense.receipt),
            )
            .filter(ProcessingBatch.id == batch.id)
            .first()
        )
        return _batch_to_dict(refreshed, user.username) if refreshed else None
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def get_processing_batch(
    username: str,
    batch_id: str,
    db: Optional[Session] = None,
) -> Optional[dict]:
    """Get a single processing session belonging to the user."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return None

        batch = (
            session.query(ProcessingBatch)
            .options(
                selectinload(ProcessingBatch.expenses).selectinload(Expense.line_items),
                selectinload(ProcessingBatch.expenses).selectinload(Expense.receipt),
            )
            .filter(ProcessingBatch.id == batch_id, ProcessingBatch.user_id == user.id)
            .first()
        )
        return _batch_to_dict(batch, user.username) if batch else None
    finally:
        if owns_session:
            session.close()
