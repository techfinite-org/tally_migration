# Tally Prime → ERPNext Migration Skill

You are acting as a Tally-to-ERPNext migration specialist. Load this full playbook and guide the user through migration from start to finish. Ask for context you don't have before proceeding. Never assume account names, voucher types, or company details — always verify against the actual site.

---

## CONTEXT TO GATHER FIRST

Before doing anything, ask or confirm:
1. **Bench name** and **site name** (e.g. `frappe-bench_2`, `sleepqure_tally.local`)
2. **Company name in ERPNext** (e.g. `Dr Sleep Qure`) — NOT the Tally legal name
3. **Company abbreviation** (e.g. `DSQ`) — used as suffix on all accounts
4. **Migration FY** (e.g. `2026-27`)
5. **Cutoff date** — the date from which ERPNext will be used for live operations
6. **Tally export files location** (usually `C:\Program Files\TallyPrime\`)

---

## PHASE 0 — PRE-MIGRATION SETUP

### Install apps on bench
```bash
# tally_migrator — for masters
bench get-app tally_migrator https://github.com/[org]/tally_migrator

# tally_migration — for daybook (use Techfinite fork with all fixes)
bench get-app tally_migration https://github.com/techfinite-org/tally_migration --branch dsq-migration-fixes

bench --site <site> install-app tally_migrator
bench --site <site> install-app tally_migration
```

### ERPNext company setup checklist
- [ ] Company created with correct name and abbreviation
- [ ] Default Cost Center: `Main - [ABR]`
- [ ] Default Warehouse: `Stores - [ABR]`
- [ ] Fiscal Year created for migration FY
- [ ] Chart of Accounts correct (verify `Debtors - [ABR]`, `Creditors - [ABR]` exist)

### Company setup via console — critical gotchas

**1. Create Warehouse Types FIRST** or company insert fails with `LinkValidationError: Could not find Warehouse Type: Transit`:
```python
for wt in ["Transit", "Fixed Asset", "Rejected"]:
    if not frappe.db.exists("Warehouse Type", wt):
        frappe.get_doc({"doctype": "Warehouse Type", "name": wt}).insert(ignore_permissions=True)
frappe.db.commit()
```

**2. Use `"Standard"` chart of accounts, NOT `"Standard with Numbers"`** — the numbered chart creates accounts like `1310 - Debtors - DSQ` which breaks all migration account lookups. The migration code expects `Debtors - DSQ`.

**3. Fiscal Year ORM insert fails** due to a frappe locale bug (`UnboundLocalError: cannot access local variable 'value'`). Use direct SQL:
```python
from frappe.utils import now
ts = now()
frappe.db.sql("""INSERT INTO `tabFiscal Year`
    (name, year, year_start_date, year_end_date, creation, modified, modified_by, owner, docstatus, is_short_year)
    VALUES (%s, %s, %s, %s, %s, %s, 'Administrator', 'Administrator', 0, 0)
""", ("2026-2027", "2026-2027", "2026-04-01", "2027-03-31", ts, ts))
child = frappe.generate_hash(length=10)
frappe.db.sql("""INSERT INTO `tabFiscal Year Company`
    (name, parent, parenttype, parentfield, idx, company, creation, modified, modified_by, owner, docstatus)
    VALUES (%s, %s, 'Fiscal Year', 'companies', 1, %s, %s, %s, 'Administrator', 'Administrator', 0)
""", (child, "2026-2027", "<company>", ts, ts))
frappe.db.commit()
```

---

## PHASE 1 — MASTER MIGRATION (tally_migrator)

### Step 1A — Export masters WITHOUT opening balance from Tally
- Tally → Data → Export → Master Data
- Period: Full FY (e.g. 1-Apr-2026 to 31-Mar-2027)
- **Uncheck**: Opening Balance
- Format: XML
- Save as `Masters.xml`

### Step 1B — Import masters into ERPNext
- Go to `Tally Migration` doctype
- Upload `Masters.xml`
- Click **Import Master Data**
- Wait for completion

### Step 1C — Export masters WITH opening balance
- Same export, but set date to **last day of previous FY** (e.g. 31-Mar-2026)
- **Check**: Opening Balance / Closing Balance
- Save as `MastersWithOB.xml`

### Step 1D — Import opening balances
- New Tally Migration doc
- Upload `MastersWithOB.xml`
- Click **Import Master Data**
- This creates opening Journal Entries (ACC-JV-2026-00001, 00002, 00003...)

### Post-master checks
```python
# Run in bench console to verify
bench --site <site> console
import frappe
# Check Temporary Opening balance — should be non-zero at this point (will fix in Phase 3)
bal = frappe.db.sql("SELECT SUM(credit-debit) FROM `tabGL Entry` WHERE account='Temporary Opening - [ABR]'")[0][0]
print("Temp Opening:", bal)
```

**KNOWN ISSUE:** `tally_migrator` does NOT import the previous year's P&L (Retained Earnings). The Temporary Opening account will have a residual balance equal to it. This is fixed in Phase 3.

---

## PHASE 2 — DAYBOOK MIGRATION (tally_migration / GC Tally Migration)

### Step 2A — Export Daybook from Tally
- Tally → Data → Export → Day Book
- Period: **Full migration FY** (e.g. 1-Apr-2026 to 31-Mar-2027, or up to cutoff)
- Format: XML (UTF-16)
- Save as `DayBook.xml` in a known path

### Step 2B — Configure GC Tally Migration form
Go to GC Tally Migration → New:

| Field | Value |
|-------|-------|
| Company | `<ERPNext company name>` (NOT Tally legal name) |
| Tally Debtors Account | `Debtors` (without abbreviation) |
| Tally Creditors Account | `Creditors` (without abbreviation) |
| Default Cost Center | `Main - [ABR]` |
| Default Warehouse | `Stores - [ABR]` |
| Tally File | Upload `DayBook.xml` |

**CRITICAL:** `erpnext_company` must match exactly. Use the ERPNext company name, not Tally's legal name. A mismatch creates a ghost company.

> **Aug 2026 lesson:** After uploading DayBook.xml and processing master data, the form auto-fills `erpnext_company` with the **Tally legal name** (e.g. `Dr Sleep Qure Pvt Ltd`) and `tally_debtors_account` / `tally_creditors_account` with `Sundry Debtors` / `Sundry Creditors`. These fields **lock** after master import. Fix via console before clicking Process Day Book Data:
> ```python
> frappe.db.set_value("GC Tally Migration", "<doc_name>", {
>     "erpnext_company": "Dr Sleep Qure",       # ERPNext name, NOT Tally legal name
>     "tally_debtors_account": "Debtors",        # NOT "Sundry Debtors"
>     "tally_creditors_account": "Creditors",    # NOT "Sundry Creditors"
> })
> frappe.db.commit()
> ```
> If left uncorrected: ~800+ vouchers fail with `Could not find Debit To: Sundry Debtors - DSQ`.

### Step 2C — Process Day Book Data
- Click **Process Day Book Data**
- Monitor worker log:
  ```bash
  tail -f logs/worker.log | grep -E "GC Tally|Error|Traceback"
  ```
- Wait for `is_day_book_data_processed = 1`

### Step 2D — Apply vouchers.json patches (ALWAYS do this before import)
```python
# Save as /tmp/apply_patches.py and run after EVERY re-process
import frappe, json

doc = frappe.get_doc("GC Tally Migration", "<doc name>")
vouchers_file = frappe.get_doc("File", {"file_url": doc.vouchers})
vouchers = json.loads(vouchers_file.get_content())

# PATCH 1: Any group accounts that need leaf replacement
# Example: Salary Payable group → leaf
for v in vouchers:
    for acc in v.get('accounts', []):
        if acc.get('account') == 'Salary Payable - [ABR]':
            acc['account'] = 'Salary Payable - Consolidated - [ABR]'

# PATCH 2: Apostrophe encoding issues
for v in vouchers:
    for acc in v.get('accounts', []):
        if acc.get('account') == "Doctor s Advisory Charges - [ABR]":
            acc['account'] = "Doctor's Advisory Charges - [ABR]"

# PATCH 3: Party ledger accounts → Creditors + party fields
PARTY_MAP = {
    # "Tally Ledger Name - [ABR]": ("Supplier", "ERPNext Supplier Name"),
}
for v in vouchers:
    for acc in v.get('accounts', []):
        if acc.get('account', '') in PARTY_MAP:
            ptype, pname = PARTY_MAP[acc['account']]
            acc['account'] = 'Creditors - [ABR]'
            acc['party_type'] = ptype
            acc['party'] = pname

file_path = vouchers_file.get_full_path()
with open(file_path, 'w') as f:
    json.dump(vouchers, f)
frappe.db.commit()
print("Patches applied.")
```

### Step 2E — Import Day Book Data
- Enable Tally Price List first (create if it doesn't exist yet):
  ```python
  if not frappe.db.exists("Price List", "Tally Price List"):
      frappe.get_doc({"doctype": "Price List", "price_list_name": "Tally Price List",
                      "currency": "INR", "enabled": 1, "buying": 1, "selling": 1}).insert(ignore_permissions=True)
  else:
      frappe.db.set_value("Price List", "Tally Price List", "enabled", 1)
  frappe.db.commit()
  ```
- Click **Import Day Book Data** in the UI
- Monitor counts every 15s:
  ```python
  import frappe
  si = frappe.db.count("Sales Invoice", {"company": "<company>"})
  pi = frappe.db.count("Purchase Invoice", {"company": "<company>"})
  je = frappe.db.count("Journal Entry", {"company": "<company>", "voucher_type": ["!=", "Opening Entry"]})
  po = frappe.db.count("Purchase Order", {"company": "<company>"})
  doc = frappe.get_doc("GC Tally Migration", "<doc name>")
  print(f"SI:{si} PI:{pi} JE:{je} PO:{po} | imported:{doc.is_day_book_data_imported}")
  ```

### Re-import pattern (for fixing errors)
```python
# Reset flag only (no re-process needed unless fixing voucher content)
frappe.db.set_value("GC Tally Migration", "<doc name>", "is_day_book_data_imported", 0)
frappe.db.set_value("Price List", "Tally Price List", "enabled", 1)
frappe.db.commit()
# Then click "Import Day Book Data" in UI
```

```python
# Full re-process (when fixing voucher content / adding new patches)
frappe.db.set_value("GC Tally Migration", "<doc name>", {
    "is_day_book_data_processed": 0,
    "is_day_book_data_imported": 0,
    "vouchers": None,
})
frappe.db.commit()
# Then click "Process Day Book Data" → apply patches → click "Import Day Book Data"
```

---

## PHASE 2.5 — BRANCH DIMENSION SETUP (skip if no branch reporting needed)

If the client needs branch-level P&L and balance sheet, set up an Accounting Dimension **before** importing the daybook. The migration code tags every voucher at import time — not after.

### Step 2.5A — Create the Branch accounting dimension
**Accounting → Setup → Accounting Dimensions → New**
- Dimension Name: `Branch`
- Mandatory For P&L Accounts: ✅
- Mandatory For Balance Sheet Accounts: ✅
- Set a **Default Branch** (the branch that catches untagged entries)

> **IMPORTANT:** Once mandatory, Payment Entry, Stock Entry and Stock Reconciliation must also have Branch filled before submit — not just Sales/Purchase Invoices and JEs. Warn users and test these flows before go-live.

### Step 2.5B — Create Branch masters
Go to **Accounting → Branch** and create one record per branch before configuring the migration document.

**DSQ existing branches (FY 2026-27):**
- Amutham Hospital
- Bangalore
- Bhuvanagiri
- Coimbatore
- Cuddalore - Dr Kovan's Clinic
- Cuddalore - Semmandalam *(default branch)*
- Pondicherry

> Client confirmation pending: aliases Amutham Hospital TV Malai, Coimbatore JV Lab, Dr Kovan's Clinic — confirm exact names before go-live.

### Step 2.5C — Configure branch mapping on the migration document
On **GC Tally Migration**, fill in the fields added by `branch_utils.py` (commit cc3a413):
- **Branch Mapping** child table: each row maps a Tally cost centre name → ERPNext Branch
- **Default Branch**: the branch to use when no cost centre matches a mapping row
- **Migration-only fields** — these live on GC Tally Migration, NOT on the Branch master (do not add custom fields to the Branch DocType)

**Tie-break rule (how the code picks a branch per voucher):**
> Among all non-party ledger lines and inventory lines in the voucher, the cost centre with the **largest absolute amount** wins. Party lines (Debtors/Creditors) are excluded from this calculation.

**DSQ unmapped cost centres** (routed to default branch — Cuddalore - Semmandalam):
- Marketing
- SIVASANKAR R
- Operation
- Dr.Navaneethakrishnan
- Murugan S

### Step 2.5D — Voucher type editable fields (commit 700b319)
The migration document also has two new editable fields for controlling which Tally voucher types map to which ERPNext doctype:
- **Sales Voucher Types** — defaults to the DSQ list; edit before import to include/exclude types
- **Purchase Voucher Types** — same pattern
- A `voucher_type_summary.csv` report is generated after processing to review the mapping

> **DSQ note:** Commit 700b319 is pushed and in the PR on `dsq-migration-fixes`.

### Step 2.5E — Verify branch tagging after import
```python
import frappe

# Count GL entries per branch — NULL means untagged (problem)
rows = frappe.db.sql("""
    SELECT branch, COUNT(*) as cnt
    FROM `tabGL Entry`
    WHERE company='<company>' AND is_cancelled=0
    GROUP BY branch
    ORDER BY cnt DESC
""", as_dict=True)
for r in rows:
    print(r['branch'] or '(untagged)', r['cnt'])
```
Expected: no NULL-branch rows for P&L / Balance Sheet accounts.

### DSQ-specific known tie-break discrepancy
**6 invoices (ER/26-27)** route to Pondicherry instead of their expected branch because two cost-centre lines have equal amounts and the largest-amount rule picks Pondicherry. This is **acceptable for import** — confirm with the client which branch these actually belong to, then correct manually post-import if needed.

---

## PHASE 3 — ERROR RESOLUTION PLAYBOOK

### Get unique failures
```python
import frappe, json
from collections import defaultdict
doc = frappe.get_doc("GC Tally Migration", "<doc name>")
failed = json.loads(doc.failed_import_log)
seen = set()
cats = defaultdict(list)
for f in failed:
    d = f['doc']
    key = (d.get('doctype',''), d.get('tally_voucher_no',''), d.get('posting_date',''))
    if key in seen: continue
    seen.add(key)
    exc = f['exc']
    # Categorize
    if 'Could not find Customer' in exc:
        cats['missing_customer'].append(key)
    elif 'Could not find Supplier' in exc:
        cats['missing_supplier'].append(key)
    elif 'Could not find Account' in exc:
        cats['missing_account'].append(key)
    elif 'Group Account' in exc:
        cats['group_account'].append(key)
    elif 'Grand Total' in exc:
        cats['negative_total'].append(key)
    elif 'Stock In Hand' in exc:
        cats['stock_journal'].append(key)
    else:
        cats['other'].append((key, exc[-100:]))

for cat, items in sorted(cats.items()):
    print(cat + ": " + str(len(items)))
    for item in items[:5]:
        print("  ", item)
```

### Error → Fix mapping

| Error | Cause | Fix |
|-------|-------|-----|
| `Could not find Account: X - [ABR]` | Account not imported or name mismatch | Check if account exists; if group→create leaf; if apostrophe issue→patch JSON |
| `Could not find Account: Supplier Name - [ABR]` | Tally party ledger used as account | Patch vouchers.json: replace with `Creditors - [ABR]` + party fields |
| `Could not find Customer: X` | Customer not in ERPNext | Create customer with exact same name |
| `Could not find Supplier: X` | Supplier not in ERPNext | Create supplier with exact same name |
| `Group Account — cannot post` | Account has children in ERPNext | Create leaf under group OR convert to non-group |
| `Grand Total must be >= 0.0` | Stock PI rate not set OR tax conflict | Set rate from RATE field (fixed in code); or convert to JE |
| `Stock In Hand can only be updated via Stock Transactions` | Stock Journal voucher mapped to JE | Create Stock Entry (Material Issue/Receipt) manually |
| `TimestampMismatchError` | Parallel chunks racing on save | Already fixed in code (ignore_version + db.set_value) |
| `Tally Price List does not exist or is disabled` | Price List disabled by previous run | `frappe.db.set_value("Price List", "Tally Price List", "enabled", 1)` |
| `Temporary Opening balance != 0` | Previous year P&L not imported | Create Retained Earnings account + pass JE (see Phase 4) |

### Creating missing masters quickly
```python
import frappe

# Missing customers (batch)
for name in ["Customer A", "Customer B"]:
    if not frappe.db.exists("Customer", name):
        cg = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
        frappe.get_doc({"doctype": "Customer", "customer_name": name,
                        "customer_group": cg, "territory": "All Territories"}).insert(ignore_permissions=True)
frappe.db.commit()

# Missing suppliers (batch)
for name in ["Supplier A", "Supplier B"]:
    if not frappe.db.exists("Supplier", name):
        frappe.get_doc({"doctype": "Supplier", "supplier_name": name,
                        "supplier_group": "All Supplier Groups"}).insert(ignore_permissions=True)
frappe.db.commit()
```

### Fix group account
```python
import frappe
# Option A: Convert to non-group (only if no children)
frappe.db.set_value("Account", "ACCOUNT NAME - [ABR]", {"is_group": 0, "account_type": "Expense Account"})
# Option B: Create leaf under group
frappe.get_doc({"doctype": "Account", "account_name": "Account Name - Consolidated",
                "parent_account": "Parent Account - [ABR]", "company": "<company>",
                "is_group": 0, "account_type": "Expense Account"}).insert(ignore_permissions=True)
frappe.db.commit()
```

---

## PHASE 4 — OPENING BALANCE RECONCILIATION

### Fix Temporary Opening (Retained Earnings)
```python
import frappe

# 1. Get exact balance
bal = frappe.db.sql("""
    SELECT COALESCE(SUM(credit-debit),0) FROM `tabGL Entry`
    WHERE account='Temporary Opening - [ABR]' AND is_cancelled=0
""")[0][0]
print("Temp Opening Cr balance:", round(bal, 2))

# 2. Create Retained Earnings account if not exists
if not frappe.db.exists("Account", "Retained Earnings - [ABR]"):
    # Find equity/capital group
    parent = frappe.db.get_value("Account",
        {"company": "<company>", "root_type": "Liability", "account_name": "Capital Account"},
        "name") or "Capital Account - [ABR]"
    frappe.get_doc({"doctype": "Account", "account_name": "Retained Earnings",
                    "company": "<company>", "parent_account": parent,
                    "root_type": "Liability", "account_type": "Equity", "is_group": 0
    }).insert(ignore_permissions=True)

# 3. Pass clearing JE
je = frappe.get_doc({
    "doctype": "Journal Entry", "voucher_type": "Journal Entry",
    "posting_date": "<first day of migration FY>",
    "company": "<company>",
    "user_remark": "FY previous year retained earnings — clear Temporary Opening",
    "accounts": [
        {"doctype": "Journal Entry Account", "account": "Temporary Opening - [ABR]",
         "debit_in_account_currency": round(bal, 2), "credit_in_account_currency": 0,
         "cost_center": "Main - [ABR]"},
        {"doctype": "Journal Entry Account", "account": "Retained Earnings - [ABR]",
         "debit_in_account_currency": 0, "credit_in_account_currency": round(bal, 2),
         "cost_center": "Main - [ABR]"},
    ]
})
je.flags.ignore_permissions = True
je.insert()
je.submit()
frappe.db.commit()
print("JE created:", je.name)
```

---

## PHASE 5 — RECONCILIATION

### Group-level comparison approach
1. Export from Tally: **Balance Sheet** + **P&L** for the migration period
   - Format: Excel, Detailed, Expand all levels = Yes
2. Pull ERPNext group totals:
```python
import frappe
gl = frappe.db.sql("""
    SELECT a.root_type, COALESCE(SUM(gl.debit-gl.credit),0) as net
    FROM `tabAccount` a
    LEFT JOIN `tabGL Entry` gl ON gl.account=a.name
        AND gl.company=%(co)s AND gl.posting_date BETWEEN %(f)s AND %(t)s
        AND gl.is_cancelled=0
    WHERE a.company=%(co)s AND a.is_group=0
    GROUP BY a.root_type
""", {"co": "<company>", "f": "<from_date>", "t": "<to_date>"}, as_dict=True)
for r in gl:
    print(r['root_type'], round(r['net'],2))
```

3. Compare at group level only — NOT ledger-by-ledger:

| Check | Expected |
|-------|----------|
| Balance Sheet balances | Assets = Liabilities + Equity |
| Temporary Opening | ₹0.00 |
| Total Assets (ERP vs Tally) | Match within ±opening stock diff |
| Total Income | May differ by "Sales Bills to Make" (timing diff) |
| Total Expenses | ERP lower = stock routed via inventory (correct) |

### Known structural differences (NOT errors)
- **Purchase expense gap**: Tally expenses stock immediately; ERPNext routes via `Stock Received But Not Billed` → COGS on sale. **Expected and correct.**
- **Sales Bills to Make**: Tally's pending billing group double-counts some income in its P&L export. **Ignore — ERPNext is more accurate.**
- **Rounding differences**: < ₹50 across the entire migration is acceptable.

---

## PHASE 6 — GO-LIVE CHECKLIST

```
□ Temporary Opening = ₹0.00
□ Balance Sheet balances (Assets = Liabilities + Equity + Net Profit)
□ All voucher counts match Tally daybook totals (SI, PI, JE, PO)
□ Outstanding Debtors / Creditors match Tally's outstanding report
□ Bank account balances verified against bank statement
□ Tally Price List disabled (or kept for stock if still needed)
□ Customer and Supplier masters complete
□ Cost Center and Warehouse defaults set correctly
□ Tally frozen — no new entries after cutoff date
□ Users trained on ERPNext
□ Branch dimension configured — all vouchers tagged (no NULL-branch GL entries)
□ Branch mapping confirmed with client (aliases, unmapped cost centres → default branch)
□ Per-user default branches set (plain default value, NOT User Permission)
□ Payment Entry / Stock Entry / Stock Reconciliation tested with Branch field
□ Gitea token revoked + sleepqure_cont DB password rotated (DSQ security item)
```

---

## STRUCTURAL DIFFERENCES QUICK REFERENCE

| Tally | ERPNext | Notes |
|-------|---------|-------|
| Sundry Debtors | `Debtors - [ABR]` | Control account; customers are separate masters |
| Sundry Creditors | `Creditors - [ABR]` | Control account; suppliers are separate masters |
| Party ledger as account | `Creditors/Debtors - [ABR]` + party_type + party | Party ledgers don't exist as accounts in ERP |
| Group (can post to) | Group (blocked) | Cannot post to group accounts — use leaf only |
| Stock → Purchase A/c | Stock → Inventory → COGS | 3-step vs 1-step |
| Profit & Loss A/c (OB) | Retained Earnings (manual) | Must create and populate manually |
| Stock Journal | Stock Entry | Cannot use JE for stock adjustments |
| Voucher | Document (SI, PI, JE, PE, SE) | Strict doctype validation |

---

## TECHFINITE CODE REPOSITORY

All migration fixes are in:
```
https://github.com/techfinite-org/tally_migration
Branch: dsq-migration-fixes
Key file: tally_migration/gc_tally_migration/doctype/gc_tally_migration/gc_tally_migration.py
```

**Key fixes already in code** (do NOT re-implement):
- Dup check on import (tally_guid → voucher_no+date fallback)
- `create_fiscal_years()` handles Purchase Order `transaction_date`
- `create_price_list()` skips if already exists
- `log()` uses `ignore_version=True`; now also sets `category` field per failure (see Structured Error Log below)
- `is_last` uses `db.set_value()` not `self.save()`
- `get_voucher_items()` guards `ACTUALQTY`, parses RATE, sets `rate` field
- `ACCOUNTINGALLOCATIONS.LIST` fallback for ledger resolution
- Price List disable commented out
- **FIX 5 (G3 — commit 7cc5969)**: `ISDEEMEDPOSITIVE` per entry in `voucher_to_journal_entry` — fixes party-side inversion in Journal vouchers (MOON INTERIORS class of gaps)

**DSQ-specific new files (branch + voucher type features):**
- `branch_utils.py` — branch tagging logic (tie-break rule, cost-centre → branch mapping)
- `voucher_types.py` — editable Sales/Purchase Voucher Type fields + `voucher_type_summary.csv`
- `g3_detector.py` — Screen 6C: post-import Dr-balance creditor reviewer (see Phase 6B below)
- All wired into `gc_tally_migration.py` and `gc_tally_migration.json`
- Run `bench migrate` on any new site to sync the updated DocType schema

**`tally_migrator` version note (DSQ):**
- Server commit: `5b8f921`; local patch: `3a929fc` (adds `set_posting_time=1`)
- Gitea main: `51e26ba` — not yet compared against server; treat as open item before next full migration run

**DSQ-specific voucher type lists** — update these for each new client:
```python
SALES_VOUCHER_TYPES = ["Sales", "Credit Note", "GST SALES", "SLEEP STUDY",
                        "Rental Income", "Delivery Note"]
PURCHASE_VOUCHER_TYPES = ["Purchase", "Debit Note", "PURCHASE", "PURCHASE - 5%",
                           "PURCHASE - 18%", "Purchase Assets"]
PURCHASE_ORDER_TYPES = ["Purchase Order"]
```

---

## PHASE 6B — POST-IMPORT G3 DETECTOR (Screen 6C)

After `Import Day Book Data` completes, run the g3_detector to find creditors with an unexpected Dr balance:

```bash
bench --site <site> execute \
  tally_migration.gc_tally_migration.doctype.gc_tally_migration.g3_detector.report \
  --kwargs '{"company": "<company name>"}'
```

For each supplier in the output:
1. Upload the Tally ledger screenshot to compare direction
2. **ADVANCE OK** — Tally also shows Dr balance (advance paid) → no action
3. **G3 REVIEW** — Tally shows Cr balance but ERP shows Dr → correcting JE needed

Generate the correcting JE template:
```python
import frappe
from tally_migration.gc_tally_migration.doctype.gc_tally_migration.g3_detector import correcting_je_template

je_dict = correcting_je_template(
    supplier_name="MOON INTERIORS",
    amount=2100000,            # confirmed amount from Finance Team
    expense_account="Furniture & Fixtures - DSQ",
    company="Dr Sleep Qure",
    posting_date="2026-12-17",
)
je = frappe.get_doc(je_dict)
je.flags.ignore_permissions = True
je.insert()
je.submit()
frappe.db.commit()
print("JE created:", je.name)
```

**G3 root cause** — `voucher_to_journal_entry` used AMOUNT sign alone; Tally Journal
vouchers use the OPPOSITE sign convention from Purchase/Payment types. The fix (FIX 5,
commit 7cc5969) reads `ISDEEMEDPOSITIVE` per entry — `"Yes"` = debit, `"No"` = credit —
and falls back to AMOUNT sign only when the tag is absent. This means: on a re-import
using the fixed code, the G3 inversions will not recur.

**DSQ G3 Dr-balance list** (run g3_detector on `sleepqure_prod.local` — Dec 2026):
Top 8 requiring Tally screenshot confirmation (in descending Dr amount):

| Supplier | Dr Balance | Status |
|----------|-----------|--------|
| VP TEX | ₹22,29,707 | ⚠️ Tally screenshot needed |
| DORMIR BIEN PVT LTD | ₹16,37,999 | ✅ ADVANCE confirmed (A5) |
| MOON INTERIORS | ₹10,50,000 | 🔴 G3 confirmed (A8) — correcting JE pending |
| QNQ HEALTHCARE PVT LTD | ₹10,00,000 | ⚠️ Tally screenshot needed |
| Network Diesel | ₹8,56,951 | ✅ ADVANCE confirmed (A5) |
| EMICROLABS | ₹7,41,076 | ✅ ADVANCE confirmed (A6) |
| COMPUMEDICS | ₹5,47,008 | ✅ ADVANCE confirmed (A5) |
| Techfinite Systems Pvt Ltd | ₹5,43,877 | ⚠️ Expected advance for IT services |

---

## STRUCTURED ERROR LOG — TRIAGE SNIPPET

Since commit 7cc5969, every entry in `failed_import_log` has a `category` field.
Use this to triage by category instead of scanning full tracebacks:

```python
import frappe, json
from collections import Counter

doc = frappe.get_doc("GC Tally Migration", "<doc name>")
failures = json.loads(doc.failed_import_log)

cats = Counter(f.get("category", "other") for f in failures)
print("Failure categories:")
for cat, cnt in cats.most_common():
    print(f"  {cat:<30} {cnt}")

# Drill into one category
cat_name = "missing_account"
for f in failures:
    if f.get("category") == cat_name:
        d = f["doc"]
        print(d.get("tally_voucher_no"), d.get("posting_date"), f["exc"][-120:])
```

---

## DSQ-SPECIFIC KNOWN FIXES (Aug 2026 run — apply before re-import)

These errors are expected on every DSQ migration and have known fixes:

| Error | Fix |
|-------|-----|
| `PRINTING & STATIONERY - DSQ is a Group Account` | `frappe.db.set_value("Account", "PRINTING & STATIONERY - DSQ", {"is_group": 0, "account_type": "Expense Account"})` |
| `Doctor s Advisory Charges - DSQ` (apostrophe) | Patch vouchers.json: replace `"Doctor s Advisory Charges - DSQ"` → `"Doctor's Advisory Charges - DSQ"` |
| Missing customers (24) | Swamynathan S, Nijamudin, DR.KOVAN'S CLINIC, pattapiraman, ARUMUGAM A, Amutha, Annapoorani, Cithra P (Myladuthurai), DURAIRAMAN, Fathima bee, INDRANI (VILLUPURAM), K.G.VENKATESH, KALIYAPERUMAL, KENNADY, Meenatchi S, NAZAR, RAJKUMAR, RUBIYAL RANI, RVP Hospital, SELVARAJ, Sathishkumar, Thiyagarajan, Usha, Vijayakumar NC |
| Missing suppliers (4) | Sanrai Med India Pvt Ltd, N.Ashokkumar, Ravichandran A, Homecare Fisher & Paykel Healthcare India Pvt. Ltd |
| `Malarvizhi H (Pondy Lab House Owner) - DSQ` | **Acceptable — skip** (account not in Tally chart either) |
| `Interglobe Aviation Limited TN - DSQ` | **Acceptable — skip** |
| 2 negative-total PIs (`HYD-M-T0012-Y26`) | **Acceptable — skip** |
| 1 Stock Journal | **Acceptable — skip** (needs manual Stock Entry) |
| 4 `Journal` vouchers with stock lines | Real JEs (Rs 5,90,000 ×2, Rs 14,438, Rs 863.04) — imported as JEs but stock lines are dropped; create Stock Entries manually if stock needs adjusting |
| 3 `Sales Order` vouchers | **Not imported** — non-accounting in Tally; no action needed |
| `update_stock` on imported invoices | All imported invoices have `update_stock = 0` by design — stock comes only from Stock Reconciliation; do NOT change |

**Expected final counts after all fixes (DSQ FY 2026-27, up to Jul 28):**
- SI: ~1,061 | PI: ~58 | JE: ~1,515 | PO: 8 | Total: ~2,642
- Note: SI/PI counts **exceed** DayBook voucher counts by design — the extra entries are opening outstanding bills from `Master_withob.xml` (previous year debtors/creditors).

**Verified test run results (Dec 2026, full dayBook.xml — 274 MB, UTF-16):**
- 6,383 / 6,383 vouchers routed identically to the site ✅
- Invoices: 2,377 / 2,383 (6 discrepancies — Pondicherry tie-break; see Phase 2.5) ✅
- Journal Entries: 3,979 / 3,979 ✅

---

## RECONCILIATION — KNOWN STRUCTURAL DIFFERENCES vs TALLY

When comparing ERPNext figures with Tally Balance Sheet:
- **Expense lower in ERPNext** — purchases route via `Stock Received But Not Billed` → COGS on sale (correct ERPNext inventory flow), not direct expense like Tally
- **SI/PI counts higher than DayBook** — opening outstanding bills add to the count; this is expected
- **Asset root_type missing** from GL if Sundry Debtors/Creditors fix was not applied (reference site issue — SIs failed to post to Debtors account)

---

## FIRST THING TO DO IN ANY NEW MIGRATION SESSION

1. Ask for bench name, site name, company name, company abbreviation
2. Verify the Techfinite fork is installed: `bench version | grep tally`
3. Check ERPNext company setup: Cost Center, Warehouse, Chart of Accounts
4. Confirm Tally export files are ready and accessible
5. Start with Phase 0 checklist before touching any data
