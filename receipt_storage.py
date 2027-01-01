"""Permanent per-user receipt storage (DB-indexed, local file bytes)."""

from datetime import datetime, timezone
import hashlib
import mimetypes
from pathlib import Path
import re
from typing import Optional
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from database import SessionLocal
from models import Receipt, User

# Storage Configuration
DATA_ROOT = Path("data")
USERS_ROOT = DATA_ROOT / "users"
USERS_ROOT.mkdir(parents=True, exist_ok=True)

# Allowed File Types (images + PDF invoices)
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".pdf"}
ALLOWED_MIME_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/bmp",
    "application/pdf",
}


# User Directory Helpers
def sanitize_username(username: str) -> str:
    """Convert username into a safe directory name."""
    if not username:
        return "unknown_user"
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", str(username))
    return safe or "unknown_user"


def get_user_directory(username: str) -> Path:
    """Get/create the directory belonging to a user."""
    directory = USERS_ROOT / sanitize_username(username)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def get_receipts_directory(username: str) -> Path:
    """Get/create the permanent receipt directory."""
    directory = get_user_directory(username) / "receipts"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _get_user(db: Session, username: str) -> Optional[User]:
    if not username:
        return None
    return db.query(User).filter(func.lower(User.username) == str(username).strip().lower()).first()


def _receipt_to_dict(record: Receipt, username: str) -> dict:
    return {
        "receipt_id": record.id,
        "original_filename": record.original_filename,
        "stored_filename": record.stored_filename,
        "relative_path": record.relative_path,
        "sha256": record.sha256,
        "mime_type": record.mime_type,
        "size_bytes": record.size_bytes,
        "uploaded_at": record.uploaded_at.isoformat() if record.uploaded_at else None,
        "request_id": record.request_id,
        "user_id": username,
        "storage_backend": record.storage_backend,
        "storage_key": record.storage_key,
    }


# Hashing
def _sha256(path: Path) -> str:
    """Calculate SHA-256 hash of a receipt to prevent duplicate uploads."""
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


# Public API
def save_receipt(
    username: str,
    source_path: str,
    original_filename: str,
    request_id: Optional[str] = None,
    db: Optional[Session] = None,
) -> dict:
    """Permanently save an uploaded receipt file and index it in the DB."""
    source = Path(source_path)
    if not source.exists():
        raise FileNotFoundError("Receipt file does not exist.")

    ext = Path(original_filename or source.name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported receipt image type.")

    file_hash = _sha256(source)

    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            raise ValueError(f"Unknown user: {username}")

        # Check for duplicate by (user_id, sha256)
        existing = (
            session.query(Receipt)
            .filter(Receipt.user_id == user.id, Receipt.sha256 == file_hash)
            .first()
        )
        if existing:
            existing_path = get_user_directory(user.username) / (existing.relative_path or "")
            if not existing_path.is_file():
                destination = get_receipts_directory(user.username) / existing.stored_filename
                destination.write_bytes(source.read_bytes())
                existing.relative_path = destination.relative_to(get_user_directory(user.username)).as_posix()
            if request_id:
                existing.request_id = request_id
            session.commit()
            return _receipt_to_dict(existing, user.username)

        receipt_id = uuid.uuid4().hex[:16]
        destination = get_receipts_directory(user.username) / f"{receipt_id}{ext}"
        destination.write_bytes(source.read_bytes())

        record = Receipt(
            id=receipt_id,
            user_id=user.id,
            original_filename=Path(original_filename or source.name).name[:255],
            stored_filename=destination.name,
            relative_path=destination.relative_to(get_user_directory(user.username)).as_posix(),
            mime_type=mimetypes.guess_type(destination.name)[0] or "application/octet-stream",
            sha256=file_hash,
            size_bytes=destination.stat().st_size,
            uploaded_at=datetime.now(timezone.utc),
            request_id=request_id,
            storage_backend="local",
        )
        session.add(record)
        session.commit()
        session.refresh(record)
        return _receipt_to_dict(record, user.username)
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def list_receipts(username: str, db: Optional[Session] = None) -> list:
    """List all receipts for a user, pruning records whose local files no longer exist."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return []

        records = (
            session.query(Receipt)
            .filter(Receipt.user_id == user.id)
            .order_by(Receipt.uploaded_at.desc())
            .all()
        )
        valid_dicts = []
        changed = False
        user_dir = get_user_directory(user.username)

        for record in records:
            if record.storage_backend != "local":
                valid_dicts.append(_receipt_to_dict(record, user.username))
                continue
            path = user_dir / (record.relative_path or "")
            if path.is_file():
                valid_dicts.append(_receipt_to_dict(record, user.username))
            else:
                session.delete(record)
                changed = True

        if changed:
            session.commit()

        return valid_dicts
    finally:
        if owns_session:
            session.close()


def get_receipt(
    username: str,
    receipt_id: str,
    db: Optional[Session] = None,
) -> Optional[dict]:
    """Retrieve metadata for a single receipt."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return None

        record = (
            session.query(Receipt)
            .filter(Receipt.id == receipt_id, Receipt.user_id == user.id)
            .first()
        )
        if not record:
            return None
        if record.storage_backend == "local":
            path = get_user_directory(user.username) / (record.relative_path or "")
            if not path.is_file():
                return None
        return _receipt_to_dict(record, user.username)
    finally:
        if owns_session:
            session.close()


def get_receipt_path(
    username: str,
    receipt_id: str,
    db: Optional[Session] = None,
) -> Optional[Path]:
    """Retrieve the physical file Path for a receipt."""
    record = get_receipt(username, receipt_id, db=db)
    if not record or not record.get("relative_path"):
        return None
    path = get_user_directory(username) / record["relative_path"]
    return path if path.is_file() else None


def delete_receipt(
    username: str,
    receipt_id: str,
    db: Optional[Session] = None,
) -> bool:
    """Delete a receipt file and its DB row (expenses.receipt_id is SET NULL via FK)."""
    owns_session = db is None
    session = db or SessionLocal()
    try:
        user = _get_user(session, username)
        if not user:
            return False

        target = (
            session.query(Receipt)
            .filter(Receipt.id == receipt_id, Receipt.user_id == user.id)
            .first()
        )
        if not target:
            return False

        path = get_user_directory(user.username) / (target.relative_path or "")
        try:
            if path.is_file():
                path.unlink()
        except OSError:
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


__all__ = [
    "ALLOWED_MIME_TYPES",
    "ALLOWED_EXTENSIONS",
    "save_receipt",
    "list_receipts",
    "get_receipt",
    "get_receipt_path",
    "delete_receipt",
]
