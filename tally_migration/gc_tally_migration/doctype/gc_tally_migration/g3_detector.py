"""
G3 Detector — Screen 6C: Creditors Dr-Balance Reviewer
=======================================================

After importing the DayBook, run this script to find suppliers whose
net balance in ERPNext is on the **Debit** side.  A Dr balance on a
Creditor can be one of two things:

  ADVANCE OK  — the company paid the supplier in advance and Tally also
                shows a Dr balance.  No action needed.

  G3 REVIEW  — Tally shows a Cr balance but ERP shows Dr.  This means
                the work-received / invoice entries were either missing
                from the DayBook export or were posted with an inverted
                party side (the ISDEEMEDPOSITIVE bug).  A correcting JE
                is needed: Dr [Expense/Asset] Cr [Supplier via Creditors].

Usage (bench console):
    exec(open('apps/tally_migration/tally_migration/gc_tally_migration/'
              'doctype/gc_tally_migration/g3_detector.py').read())

Or run directly:
    bench --site <site> execute \\
        tally_migration.gc_tally_migration.doctype.gc_tally_migration.g3_detector.report

The function prints a table and returns a list of dicts for further
programmatic use.
"""

import frappe


def report(company: str | None = None) -> list[dict]:
	"""
	Print and return all suppliers with a net Dr balance in GL.

	Each row:
	  supplier        – supplier name (ERP master name, e.g. SUP-2026-00001)
	  supplier_name   – display name
	  net_dr          – net debit balance (positive = Dr, negative = Cr)
	  gl_dr           – total GL debits for this party
	  gl_cr           – total GL credits for this party
	"""
	if not company:
		# Guess the first company if not given
		company = frappe.db.get_single_value("Global Defaults", "default_company")
		if not company:
			company = frappe.db.sql("SELECT name FROM `tabCompany` LIMIT 1")[0][0]

	rows = frappe.db.sql(
		"""
		SELECT
			gl.party                              AS supplier,
			s.supplier_name                       AS supplier_name,
			ROUND(SUM(gl.debit  - gl.credit), 2)  AS net_dr,
			ROUND(SUM(gl.debit),  2)              AS gl_dr,
			ROUND(SUM(gl.credit), 2)              AS gl_cr
		FROM `tabGL Entry` gl
		JOIN `tabSupplier` s ON s.name = gl.party
		WHERE
			gl.company        = %(company)s
			AND gl.party_type = 'Supplier'
			AND gl.is_cancelled = 0
		GROUP BY gl.party, s.supplier_name
		HAVING net_dr > 0.01
		ORDER BY net_dr DESC
		""",
		{"company": company},
		as_dict=True,
	)

	if not rows:
		print(f"\n✅  No Dr-balance suppliers found for company '{company}'.\n"
			  "    All creditors have Cr balances — no G3 candidates.")
		return []

	print(f"\n{'='*80}")
	print(f"  G3 Detector — Creditors with Dr Balance  |  Company: {company}")
	print(f"{'='*80}")
	print(f"  {'#':>3}  {'Supplier':<45}  {'Net Dr':>14}  {'Status'}")
	print(f"  {'-'*3}  {'-'*45}  {'-'*14}  {'-'*20}")

	for idx, r in enumerate(rows, 1):
		# Cannot determine ADVANCE vs G3 without Tally screenshot — mark all as REVIEW
		status = "⚠️  REVIEW (upload Tally ledger)"
		print(f"  {idx:>3}  {r.supplier_name:<45}  ₹{r.net_dr:>13,.2f}  {status}")

	print(f"{'='*80}")
	print(f"\n  Total Dr-balance suppliers: {len(rows)}")
	print(
		"\n  For each supplier:\n"
		"  • If Tally also shows Dr balance → ADVANCE OK (no action)\n"
		"  • If Tally shows Cr balance     → G3 — pass correcting JE:\n"
		"      Dr [Expense/Asset Account]  ₹X\n"
		"      Cr [Creditors - <ABR>]  party=Supplier  ₹X\n"
	)

	return rows


def correcting_je_template(supplier_name: str, amount: float,
                           expense_account: str, company: str,
                           posting_date: str = "2026-12-17") -> dict:
	"""
	Return (but do NOT submit) a correcting JE dict for a G3 supplier.

	Pass this to frappe.get_doc(...).insert().submit() after Finance Team
	confirms the expense account.

	Args:
		supplier_name   : ERP Supplier *display* name (supplier_name field)
		amount          : positive amount in INR
		expense_account : full account name with abbreviation, e.g.
		                  'Furniture & Fixtures - DSQ'
		company         : ERPNext company name
		posting_date    : posting date for the JE (default = migration cutoff)
	"""
	supplier_doc = frappe.db.get_value(
		"Supplier", {"supplier_name": supplier_name}, "name"
	)
	if not supplier_doc:
		raise ValueError(f"Supplier not found: {supplier_name}")

	creditors_account = frappe.db.get_value(
		"Company", company, "default_payable_account"
	)
	if not creditors_account:
		raise ValueError(f"No default payable account for company: {company}")

	cost_center = frappe.db.get_value("Company", company, "cost_center")

	return {
		"doctype": "Journal Entry",
		"voucher_type": "Journal Entry",
		"posting_date": posting_date,
		"company": company,
		"user_remark": (
			f"G3 correcting entry — {supplier_name}: "
			f"work-received / liability recognition missing from Tally DayBook import. "
			f"Ref: DSQ Migration Sign-Off A8."
		),
		"accounts": [
			{
				"doctype": "Journal Entry Account",
				"account": expense_account,
				"debit_in_account_currency": amount,
				"credit_in_account_currency": 0,
				"cost_center": cost_center,
			},
			{
				"doctype": "Journal Entry Account",
				"account": creditors_account,
				"party_type": "Supplier",
				"party": supplier_doc,
				"debit_in_account_currency": 0,
				"credit_in_account_currency": amount,
				"cost_center": cost_center,
			},
		],
	}


if __name__ == "__main__":
	# Run as a bench script: bench --site <site> execute ... or exec()
	report()
