from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from database import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[Optional[str]] = mapped_column(String(255), unique=True, index=True, nullable=True)
    name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    receipts: Mapped[list["Receipt"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    batches: Mapped[list["ProcessingBatch"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    expenses: Mapped[list["Expense"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    line_items: Mapped[list["LineItem"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    upi_api_keys: Mapped[list["UpiApiKey"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )
    upi_transactions: Mapped[list["UpiTransaction"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )


class Receipt(Base):
    __tablename__ = "receipts"
    __table_args__ = (
        UniqueConstraint("user_id", "sha256", name="uq_receipts_user_sha256"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # existing receipt_id
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )

    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    relative_path: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)

    sha256: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Optional for Render / object storage persistence
    storage_backend: Mapped[str] = mapped_column(
        String(16), default="local", server_default="local", nullable=False
    )  # "local" / "s3" / "r2"
    storage_key: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    # Relationships
    user: Mapped["User"] = relationship(back_populates="receipts")
    expenses: Mapped[list["Expense"]] = relationship(
        back_populates="receipt", passive_deletes=True
    )


class ProcessingBatch(Base):
    __tablename__ = "processing_batches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # batch_id
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    # Relationships
    user: Mapped["User"] = relationship(back_populates="batches")
    expenses: Mapped[list["Expense"]] = relationship(
        back_populates="batch", passive_deletes=True
    )


class Expense(Base):
    __tablename__ = "expenses"
    __table_args__ = (
        Index("ix_expenses_user_invoice_date", "user_id", "invoice_date"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    batch_id: Mapped[Optional[str]] = mapped_column(
        String(64),
        ForeignKey("processing_batches.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    receipt_id: Mapped[Optional[str]] = mapped_column(
        String(64),
        ForeignKey("receipts.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    data_source: Mapped[str] = mapped_column(
        String(32), default="ai_ocr", nullable=False
    )  # "ai_ocr" / "manual_entry"
    document_hash: Mapped[Optional[str]] = mapped_column(
        String(64), index=True, nullable=True
    )
    expense_key: Mapped[Optional[str]] = mapped_column(
        String(128), index=True, nullable=True
    )  # for dedup

    # Core normalized columns for fast SQL filtering/grouping
    vendor_name: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    invoice_number: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    invoice_date: Mapped[Optional[date]] = mapped_column(Date, index=True, nullable=True)
    due_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    expense_category: Mapped[Optional[str]] = mapped_column(
        String(100), index=True, nullable=True
    )
    currency_code: Mapped[str] = mapped_column(
        String(3), default="INR", server_default="INR", nullable=False
    )

    # Monetary amounts
    subtotal: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    discount_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    total_tax_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    shipping_charges: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    other_charges: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    grand_total: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    amount_paid: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    balance_due: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)

    # Tax breakdown
    cgst_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    sgst_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    igst_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    vat_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    sales_tax_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    tax_cess_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)

    # Payment & tax IDs
    vendor_gstin: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    payment_method: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    payment_transaction_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    # Validation / Review columns (Feature #3)
    validation_status: Mapped[str] = mapped_column(
        String(32), default="UNKNOWN", server_default="UNKNOWN", index=True, nullable=False
    )  # "VALID" / "REVIEW_REQUIRED" / "UNKNOWN" / "VERIFIED"
    line_items_diff: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    accounting_diff: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    tax_diff: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    raw_ocr_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # Backup of full Gemini JSON payload
    raw_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)

    # Relationships
    user: Mapped["User"] = relationship(back_populates="expenses")
    batch: Mapped[Optional["ProcessingBatch"]] = relationship(back_populates="expenses")
    receipt: Mapped[Optional["Receipt"]] = relationship(back_populates="expenses")
    line_items: Mapped[list["LineItem"]] = relationship(
        back_populates="expense", cascade="all, delete-orphan", passive_deletes=True
    )


class LineItem(Base):
    __tablename__ = "line_items"
    __table_args__ = (
        Index("ix_line_items_user_norm_desc", "user_id", "normalized_description"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    expense_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("expenses.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )

    sku: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    normalized_description: Mapped[Optional[str]] = mapped_column(
        String(512), index=True, nullable=True
    )  # lowercase/stripped for price tracking
    hsn_sac_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    quantity: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4), nullable=True)
    unit_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4), nullable=True)
    discount_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    taxable_value: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    tax_percentage: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    tax_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    total_item_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)

    # Relationships
    expense: Mapped["Expense"] = relationship(back_populates="line_items")
    user: Mapped["User"] = relationship(back_populates="line_items")


class UpiApiKey(Base):
    __tablename__ = "upi_api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    label: Mapped[str] = mapped_column(String(100), nullable=False, default="Android Companion")
    key_prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="upi_api_keys")


class UpiTransaction(Base):
    __tablename__ = "upi_transactions"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key", name="uq_upi_txns_user_dedupe"),
        Index("ix_upi_txns_user_datetime", "user_id", "txn_datetime"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    txn_datetime: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    direction: Mapped[str] = mapped_column(String(16), index=True, nullable=False)  # "PAID" / "RECEIVED"
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), index=True, nullable=False)
    counterparty_name: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    counterparty_vpa: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    utr_ref: Mapped[Optional[str]] = mapped_column(String(128), index=True, nullable=True)
    bank_or_app: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    category: Mapped[str] = mapped_column(
        String(100), index=True, default="General", server_default="General", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(32), index=True, default="SUCCESS", server_default="SUCCESS", nullable=False
    )  # "SUCCESS" / "PENDING" / "FAILED"
    source: Mapped[str] = mapped_column(
        String(32), default="android_sms", server_default="android_sms", nullable=False
    )  # "android_sms" / "android_notification" / "manual" / "simulated"
    dedupe_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="upi_transactions")

