# AI CFO — Technical Documentation

**Period Covered:** December 29, 2026 – January 1, 2027  
**Stack:** Python 3.11 · FastAPI · SQLAlchemy 2.0 (`2.0.44`) · PostgreSQL (SQLite-compatible) · Google Gemini (`google-genai`) · Groq (fallback router) · Pandas · NumPy · Plotly · Jinja2 · bcrypt · PyJWT

---

## 1. System Architecture

```mermaid
flowchart LR
    U["Browser (Jinja2 + JS + Plotly)"] --> API["FastAPI (main.py)"]

    subgraph Core["Business Logic & AI Layer"]
        OCR["ocr_extraction.py<br/>Batch Orchestrator"]
        FP["financial_processor.py<br/>Gemini Vision / PDF + Validator"]
        FC["spend_forecaster.py<br/>WMA / OLS / Holt-Winters"]
        TOOLS["cfo_tools.py<br/>SQL-Grounded Tool Calling"]
        SIM["runway_simulator.py<br/>Scenario Engine"]
    end

    subgraph Data["Persistence Layer (SQLAlchemy 2.0)"]
        DB["database.py + models.py"]
        PG[("PostgreSQL<br/>(DATABASE_URL)")]
        FS[("Local Vault<br/>data/users/&lt;user&gt;/receipts/")]
    end

    API --> OCR --> FP --> GEM["Google Gemini API"]
    API --> TOOLS --> GEM
    API --> FC
    API --> SIM
    API --> DB --> PG
    API --> FS
```

---

## 2. Database Schema (`database.py` & `models.py`)

`database.py` centralizes `engine`, `SessionLocal`, `Base` (SQLAlchemy 2.0 `DeclarativeBase`), and `get_db()`.
- Normalizes Render-style `postgres://` URLs to `postgresql://`.
- Attaches a SQLite `connect` event listener executing `PRAGMA foreign_keys=ON` so `ON DELETE CASCADE` / `SET NULL` are enforced in SQLite as well as PostgreSQL.

```mermaid
erDiagram
    users ||--o{ receipts : owns
    users ||--o{ processing_batches : owns
    users ||--o{ expenses : owns
    users ||--o{ line_items : owns
    processing_batches ||--o{ expenses : groups
    receipts ||--o{ expenses : backs
    expenses ||--o{ line_items : contains

    users {
        int id PK
        string username UK
        string password_hash
        string email UK
        string name
        timestamptz created_at
    }
    receipts {
        string id PK
        int user_id FK
        string original_filename
        string stored_filename
        string relative_path
        string mime_type
        string sha256
        int size_bytes
        timestamptz uploaded_at
        string request_id
        string storage_backend
        string storage_key
    }
    processing_batches {
        string id PK
        int user_id FK
        timestamptz processed_at
    }
    expenses {
        string id PK
        int user_id FK
        string batch_id FK
        string receipt_id FK
        string data_source
        string document_hash
        string expense_key
        string vendor_name
        string invoice_number
        date invoice_date
        date due_date
        string expense_category
        string currency_code
        numeric subtotal
        numeric discount_amount
        numeric total_tax_amount
        numeric shipping_charges
        numeric other_charges
        numeric grand_total
        numeric amount_paid
        numeric balance_due
        numeric cgst_amount
        numeric sgst_amount
        numeric igst_amount
        numeric vat_amount
        numeric sales_tax_amount
        numeric tax_cess_amount
        string vendor_gstin
        string payment_method
        string payment_transaction_id
        string validation_status
        numeric line_items_diff
        numeric accounting_diff
        numeric tax_diff
        text raw_ocr_text
        timestamptz reviewed_at
        timestamptz created_at
        timestamptz updated_at
        json raw_payload
    }
    line_items {
        int id PK
        string expense_id FK
        int user_id FK
        string sku
        text description
        string normalized_description
        string hsn_sac_code
        numeric quantity
        numeric unit_price
        numeric discount_amount
        numeric taxable_value
        float tax_percentage
        numeric tax_amount
        numeric total_item_amount
    }
```

### Key Schema Design Decisions
- **Precision:** All currency columns use `Numeric(12, 2)`; `LineItem.quantity` and `LineItem.unit_price` use `Numeric(12, 4)` (`Decimal` serialized to `float` at the API/template boundary).
- **Multi-tenant integrity:** `user_id` is `NOT NULL` across `receipts`, `processing_batches`, `expenses`, and `line_items`.
- **Constraints & Indexes:**
  - `uq_receipts_user_sha256` on `receipts (user_id, sha256)`
  - `ix_expenses_user_invoice_date` on `expenses (user_id, invoice_date)`
  - `ix_line_items_user_norm_desc` on `line_items (user_id, normalized_description)` (prepared for recurring item price tracking)
- **Live batch aggregates:** `ProcessingBatch` intentionally omits stored `invoice_count` / `total_amount` columns; `processing_history.py` computes them dynamically from linked `Expense` rows, eliminating drift on edits/deletes.

---

## 3. Chronological Log of Changes

### Phase 1 — Code Audit & Database Foundation
- Audited entire codebase and identified security, auth, data-integrity, runtime, and UI issues.
- Created `database.py` and resolved issues in `models.py`:
  - Fixed invalid relative import (`from .database import Base` → `from database import Base`).
  - Aligned `User` with `main.py` and existing `data/users.db` (`username`, `password_hash`, optional `email`, `name`, `created_at`).
  - Enforced `nullable=False` on `user_id`, upgraded `Float` → `Numeric`, added `created_at`/`updated_at`, composite indexes, and `passive_deletes=True`.
- Updated `requirements.txt`: pinned `sqlalchemy>=2.0,<3.0` and added `python-dateutil`.
- Fixed SQL `ILIKE` wildcard bug in `/register` and `/login` (`func.lower(User.username) == clean_username.lower()`).
- Added env-driven `COOKIE_SECURE` flag on JWT session cookie (`main.py`).
- Converted storage modules to SQLAlchemy while keeping backward-compatible dict shapes (`expense_to_dict()`):
  - `expense_processing.py` — CRUD, `build_expense_model()`, `expense_to_dict()`, `compute_expense_key()` (SHA-256 normalized key), `normalize_description()`, dedup by `document_hash` and `expense_key`.
  - `processing_history.py` — `ProcessingBatch` queries with live `invoice_count` & `total_amount`.
  - `receipt_storage.py` — `Receipt` DB index paired with local file bytes under `data/users/<safe_user>/receipts/`.
- Removed duplicate `engine`/`SessionLocal`/`Base`/`User`/`get_db` definitions and duplicate imports from `main.py`.
- In `/api/generate-report-stream`, switched DB writes inside `event_generator()` to an isolated `with SessionLocal() as stream_db:` context.
- Disabled cross-user global writes (`save_batch_results()`) in `ocr_extraction.py` and fixed resulting `NameError` on `save_time`.
- Migrated PostgreSQL cleanly (exported legacy snapshot to `data/backups/target_db_backup_20261229_180642.json`, merged legacy SQLite `data/users.db.bak` + JSON files, reset PostgreSQL serial sequences `users_id_seq` / `line_items_id_seq`).
- Deduplicated legacy test data in PostgreSQL (backed up to `data/backups/pre_dedupe_krish_20261229_181651.json`), reducing `krish` from `260` rows (`₹9,374,317.26`) to `14` unique rows (`₹1,104,134.30`) and removing `22` empty batches.
- Fixed CSS variable `--mint` missing in `templates/report.html` and fixed `llm_item` SSE event matching (`data.file` → `data.filename`) in `templates/index.html`.

### Phase 2 — Feature #3: Human-in-the-Loop Review Queue (`/review`)
- Added pure-Python, discount-aware review helpers to `expense_processing.py`:
  - `recalculate_validation(data)` (zero LLM client coupling)
  - `get_review_count(username, db)`
  - `get_review_queue(username, status_filter, db)`
  - `save_expense_review(username, expense_id, payload, db)` (atomic header/totals/tax update, `LineItem` replacement, validation recalculation, `VERIFIED` transition + `reviewed_at`)
- Added routes in `main.py`: `GET /review`, `GET /api/review`, `GET /api/review/count`, `PUT /api/expenses/{expense_id}/review`.
- Built `templates/review.html` with status filter tabs (`Needs Review`, `Mismatch`, `Unknown`, `Verified`, `Valid`), scrollable queue strip, zoomable/rotatable receipt viewer (and inline PDF `<iframe>`), live diff cards, tax breakdown drawer, editable line-item table, and safe DOM APIs.
- Updated `report_utils.py` (`metrics.review_count`, `metrics.pending_review_total`) and `templates/report.html` to replace hardcoded `✓ Balanced` with dynamic audit status linking to `/review`.
- Added **Review** nav links + pending badge counts across all templates.

### Phase 3 — Data & Business Logic Hardening (#9–#14)
- **#9 Pre-OCR dedup & SSE error events:**
  - Added `_sha256_file()` and `_partition_duplicate_paths()` in `main.py` before invoking `process_invoices()` in both `/generate-report` and `/api/generate-report-stream`.
  - Emits `llm_skip` (duplicates) and `llm_error` (failed reads/extractions) SSE events; updated `templates/index.html` HUD styles/handlers (`Skipped`, `Failed`, `⚠ Review`).
- **#10 Multi-page PDF invoice support:**
  - Enabled `.pdf` / `application/pdf` in `receipt_storage.py` and `/upload` (`main.py`).
  - Added `parse_pdf_with_gemini()` in `financial_processor.py` with `%PDF-` header check and direct `types.Part.from_bytes(..., mime_type="application/pdf")` call (`temperature=0`).
  - Updated `ocr_extraction.py` to bypass Pillow for `.pdf` files.
  - Updated `templates/index.html` (drag/drop), `templates/receipts.html` (PDF tile), and `templates/review.html` (`<iframe>` preview via `receipt_mime_type`).
- **#11 Richer AI CFO chat context & prompt separation:**
  - Upgraded CSV context to include `Subtotal`, `Discount`, `Tax`, `Amount`, `Currency`, `PaymentMethod`, `Status`, `ItemCount`, `ItemsSummary`.
  - Added multi-turn `history` (last 6 turns), `system_instruction`, `<ledger_data>` / `<user_question>` delimiters, and `GEMINI_CHAT_MODEL` env var (`main.py` and `runway_simulator.py`).
- **#12 Sync `/reports` edits with validation & visuals:**
  - `update_user_expense()` in `expense_processing.py` recomputes `expense_key`, diffs, and `validation_status`.
  - `templates/report.html`: switched category edit to canonical `<select>`, added `encodeURIComponent(id)`, preserved `-` in `recalculateTotal()`, guarded non-ISO dates, and reloads after edit/delete.
- **#13 Multi-receipt batch suggestions:**
  - `report_utils.py` aggregates all batch items (total spend, top vendor, top category, combined tax, % of all-time ledger) when `len(target_expenses) > 1`.
- **#14 Pydantic validation on simulator APIs:**
  - Added `SimulationRequest(BaseModel)` with `Field` bounds checks on `POST /api/simulator/simulate` and `POST /api/simulator/advisory` (HTTP `422` instead of `500`).

### Phase 4 — Workspace Cleanup
- Removed ~21.7 MB / 490+ stale files: `temp_uploads/`, `temp/`, `__pycache__/`, `config/__pycache__/`, leftover `alembic/` `.pyc` dir, deprecated global `database/`, `data/expenses.json`, empty `data/users/saim/`, root scratch files (`newplot.png`, `receipt.jpeg`, `receipt_data.json`, `structured_receipt.json`, `test.py`, `building.ipynb`, `practice.ipynb`), migrated JSON files (`data/users/krish/*.json`), old `data/users.db`, and one-time scripts (`migrate_json_to_db.py`, `dedupe_expenses.py`).

### Phase 5 — Power / Utility Bill Parsing Fixes
- Inspected actual Torrent Power bills (`invoices/receipt13.jpeg`, `receipt14.jpeg`, `receipt15.jpeg`) vs PostgreSQL rows.
- Added **`UTILITY / ELECTRICITY BILLS`** section in `config/system_prompt.txt`:
  - Bilingual label alignment, `grand_total` = exact decimal `Amount Upto Due Date` from left Particulars table (ignoring rounded coupon/summary values), `subtotal` = `Total Energy Charges (a+b+c+d+e)`, `other_charges` = provider arrears, `total_discount_amount` = prompt payment discount, `invoice_number` = Service Number, `due_date`, and excluding summary/tax/arrears/discount/late-fee rows from `line_items`.
- Added `electricity_duty_amount` to `config/financial_schema.json` (`tax_breakdown`), `tax_keys` in both `financial_processor.py` and `expense_processing.py`, and `expense_to_dict()`.
- Increased `MAX_IMAGE_WIDTH` from `1200` → `1800` in both `financial_config.py` and `config/settings.py`.
- Added `temperature=0` across `parse_image_with_gemini_vision()`, `parse_pdf_with_gemini()`, and `_execute_gemini_json_call()`.
- Switched `GEMINI_MODEL=gemini-2.5-flash` in `.env`.
- Fixed discount-aware `accounting_total` in `financial_processor.py` (picks closer of `subtotal + tax + ship + other` vs `subtotal - discount + tax + ship + other`).

### Phase 6 — Features #6 & #7
- **Feature #6 (`spend_forecaster.py`):**
  - Tiered model selection: Weighted Moving Average (`< 3 mo`), OLS Linear Trend (`3–11 mo`), Holt-Winters (`>= 12 mo` when `statsmodels` is available, graceful fallback to OLS).
  - Optional IQR outlier filter (`Q3 + 1.5 * IQR`), expanding uncertainty band (`sigma * sqrt(i+1) * 1.28`), holdout MAE/MAPE on latest month (`n >= 4`), and Plotly figure output.
  - Wired `GET /api/forecast` (`main.py`) and **Exhibit G** inside `templates/report.html`.
- **Feature #7 (`cfo_tools.py`):**
  - Corrected `Expense.filter` → `db.query(Expense).filter`, fixed `year_month` range comparison (`[month_start, next_month_start)`), fixed `get_category_totals` / `"category"` typos, added `get_monthly_spend()`, `electricity_duty` reporting, and safe date/limit validation.
  - Wired `make_cfo_tools(db, user_row.id)` into `POST /api/chat` for `scope != "current"` using Gemini automatic function calling (`temperature=0.1`), returning clickable `/receipts/{id}` links with CSV fallback on error.

---

## 4. Current API Surface (`main.py`)

| Method | Path | Auth | Purpose |
| :---: | :--- | :---: | :--- |
| `GET` | `/auth` | Public | Login / register page |
| `POST` | `/register`, `/login` | Public | Bcrypt auth + JWT HTTP-only cookie (`func.lower` lookup) |
| `GET` | `/logout` | Public | Clear session cookie |
| `GET` | `/` | Required | Upload dashboard & manual entry |
| `GET` | `/reports` | Required | Analytics report (`scope=current\|all`, `batch_id`) + Exhibit G forecast |
| `POST` | `/generate-report` | Required | Synchronous batch extraction (with pre-OCR dedup) |
| `POST` | `/api/generate-report-stream` | Required | SSE streaming extraction (`llm_item`, `llm_skip`, `llm_error`) |
| `POST` | `/add-manual-expense` | Required | Add manual expense entry |
| `PUT` / `DELETE` | `/api/expenses/{expense_id}` | Required | Edit (re-validates) / delete expense |
| `GET` | `/review` | Required | Side-by-side Review Queue UI |
| `GET` | `/api/review`, `/api/review/count` | Required | Queue items (status filter) & pending badge count |
| `PUT` | `/api/expenses/{expense_id}/review` | Required | Save header/totals/tax/line_items, re-validate, optional `VERIFIED` |
| `GET` | `/receipts`, `/api/receipts` | Required | Receipt Vault UI & JSON list |
| `GET` | `/receipts/{receipt_id}`, `.../download` | Required | Inline view (images/PDF) & download |
| `POST` | `/upload` | Required | Direct Vault upload (images + PDF) with optional `auto_process` |
| `POST` | `/api/receipts/{receipt_id}/process` | Required | Run extraction on an existing Vault file |
| `DELETE` | `/api/receipts/{receipt_id}` | Required | Delete file + DB row (`expenses.receipt_id → NULL`) |
| `GET` | `/ledger`, `/ledger/{batch_id}` | Required | Batch history & snapshot detail (live aggregates) |
| `POST` | `/api/chat` | Required | SQL-tool-calling CFO chat (`scope=all`) / CSV chat (`scope=current`) |
| `GET` | `/api/forecast` | Required | ML time-series spend forecast (`horizon`, `category`, `exclude_outliers`) |
| `GET` | `/simulator` | Required | Runway & What-If Scenario Simulator |
| `POST` | `/api/simulator/simulate`, `.../advisory` | Required | Pydantic-validated (`SimulationRequest`) simulation & Gemini advisory |

---

## 5. Benchmarks & Verification Summary

### Live 21-Invoice Upload Benchmark (PostgreSQL + Gemini Free Tier)
- Image prep (sequential Pillow resize): **`2.15s`** (3.8%)
- Gemini Vision calls (21 files, `MAX_GROQ_WORKERS = 5`): **`53.90s`** (96.2%)
- Page renders: `/receipts` **`0.01s`**, `/ledger` **`0.03s`**, `/review` **`0.03s`**, `/reports?scope=all` **`0.28s`**, `/reports?scope=current` **`1.15s`**
- Root cause of slowness / 10 failures: hitting **`gemini-3.5-flash-lite` Free Tier `15 RPM` limit** (`40 × 429`), `11 × 503 UNAVAILABLE` spikes, and pre-change duplicate calls (12 of 21 files were already in DB — now fixed via pre-OCR SHA-256 dedup).

### Power Bill Live Re-Test (`gemini-2.5-flash`, `temperature=0`, `MAX_IMAGE_WIDTH=1800`)
- **`receipt13.jpeg`**: `invoice_number = 13011658185`, `subtotal = 803.28`, `electricity_duty_amount = 128.52` (`tax_diff = 0.0`), `discount = 8.03`, `other_charges = 800.71`, `grand_total = 1732.51` (`acc_diff = 0.0`). Crease-induced 1-row shift in `line_items` properly flagged `REVIEW_REQUIRED`.
- **`receipt14.jpeg`**: `invoice_number = 13013236679`, `subtotal = 966.42`, `electricity_duty_amount = 72.48`, `sales_tax_amount = 14.85`, `discount = 9.66`, `other_charges = 926.66`, exact 3 non-zero line items (`468.00 + 390.78 + 107.64 = 966.42`). Rounded `grand_total = 1980.00` vs `1980.41` (`acc_diff = -0.40`) properly flagged `REVIEW_REQUIRED`.

### Automated Tests Passed
- **PostgreSQL migration & dedup:** `3 users`, `12 receipts`, `26 batches`, `96 expenses`, `463 line items` migrated idempotently; dedup reduced `260` → `14` unique rows (pre-backup saved).
- **Live batch sync:** Edit/delete immediately updated `ProcessingBatch.total_amount` and `invoice_count`.
- **Review Queue:** Detected pending items, re-validated `VALID` (`line_diff=8.0, acc_diff=0.0, tax_diff=0.0`), verified `VERIFIED` transition and `pending_count` decrement.
- **Data/Logic fixes (#9–#14):** PDF magic-byte guard, pre-OCR dedup (existing + in-batch), edit re-validation, multi-receipt batch suggestions, Pydantic `422`/`200` checks.
- **Features #6 & #7:**
  - `#6`: `Linear Trend (OLS)`, `outliers_removed = 1`, `avg = 2500.0`, holdout `MAPE = 0.0%`.
  - `#7`: All 5 SQL tools verified exact numbers including `electricity_duty`.

---

## 6. Known Open Items (Out of Scope for Current College Demo)
- **Security hardening (deferred):** HTML sanitization (`nh3` / DOMPurify) on chat, HUD, and simulator advisory output; ≥ 32-byte `SECRET_KEY` with no default fallback; CSRF tokens; server-side upload byte limit + Pillow `img.verify()`; rate limiting; password policy; security headers.
- **Deployment persistence:** Move receipt image bytes from local disk (`data/users/<user>/receipts/`) to S3 / Cloudflare R2 / Supabase Storage for ephemeral hosts like Render.
- **Reliability & disk hygiene:** Cleanup `temp_uploads/` & `temp/requests/` inside `finally:` blocks; add token-bucket pacing / model fallback inside `parse_image_with_gemini_vision()` for large batches under 15 RPM free-tier quotas.
- **Future feature candidates:** Feature #4 Line-Item Explorer & unit-price tracking (`/items`), Budgets + Anomaly Detection, GST Center + `.xlsx` export, Due-Date Bills Payable tracker, Actual Income log feeding `/simulator`, and vendor alias normalization.
