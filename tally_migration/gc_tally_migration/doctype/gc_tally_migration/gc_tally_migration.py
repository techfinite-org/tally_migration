# Copyright (c) 2026, Greycube Technologies and contributors
# For license information, please see license.txt

import json
import re
import sys
import traceback
import zipfile
from decimal import Decimal


import frappe
from bs4 import BeautifulSoup as bs
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import (
	create_custom_fields as _create_custom_fields,
)
from frappe.model.document import Document
from frappe.utils.data import format_datetime

from erpnext import encode_company_abbr
from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import create_charts
from erpnext.accounts.doctype.chart_of_accounts_importer.chart_of_accounts_importer import (
	unset_existing_data,
)

from .branch_utils import BranchMap, CoverageStats, voucher_allocations
from .voucher_types import VoucherTypeStats, voucher_type_sets

PRIMARY_ACCOUNT = "Primary"
VOUCHER_CHUNK_SIZE = 500


def _categorise_error(exc: str) -> str:
	"""Return a short slug describing why a voucher failed to import.

	Used by the ``log()`` method to annotate every entry in ``failed_import_log``
	so the post-import triage snippet can bucket failures instantly.
	"""
	if "Could not find Customer" in exc:
		return "missing_customer"
	if "Could not find Supplier" in exc:
		return "missing_supplier"
	if "Could not find Account" in exc:
		return "missing_account"
	if "is a Group Account" in exc or "Group Account" in exc:
		return "group_account"
	if "Grand Total" in exc:
		return "negative_total"
	if "Stock In Hand" in exc or "Stock Received But Not Billed" in exc:
		return "stock_journal"
	if "exchange_rate" in exc.lower():
		return "exchange_rate"
	if "DuplicateEntryError" in exc:
		return "duplicate"
	if "ISDEEMEDPOSITIVE" in exc:
		return "party_side_inversion"
	return "other"



@frappe.whitelist()
def new_doc(document):
	document = json.loads(document)
	doctype = document.pop("doctype")
	document.pop("name", None)
	doc = frappe.new_doc(doctype)
	doc.update(document)

	return doc


class GCTallyMigration(Document):
	def validate(self):
		failed_import_log = json.loads(self.failed_import_log)
		sorted_failed_import_log = sorted(failed_import_log, key=lambda row: row["doc"].get("creation") or "")
		self.failed_import_log = json.dumps(sorted_failed_import_log)

	def autoname(self):
		if not self.name:
			self.name = "Tally Migration on " + format_datetime(self.creation)

	def get_collection(self, data_file):
		def sanitize(string):
			return re.sub("&#4;", "", string)

		def emptify(string):
			string = re.sub(r"<\w+/>", "", string)
			string = re.sub(r"<([\w.]+)>\s*<\/\1>", "", string)
			string = re.sub(r"\r\n", "", string)
			return string

		def sanitize_xml(content):
			content = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F]', '', content)
			def repl(match):
				code = int(match.group(1))
				if code in (9,10,13):
					return match.group(0)
				return ''
			content = re.sub(r'&#(\d+);', repl, content)
			
			return content

		master_file = frappe.get_doc("File", {"file_url": data_file})
		master_file_path = master_file.get_full_path()

		if zipfile.is_zipfile(master_file_path):
			with zipfile.ZipFile(master_file_path) as zf:
				encoded_content = zf.read(zf.namelist()[0])
				try:
					content = encoded_content.decode("utf-8-sig")
				except UnicodeDecodeError:
					content = encoded_content.decode("utf-16")
		else:
			with open(master_file_path, "r", encoding='utf-8', errors='ignore') as f:
				content = f.read()
		
		content = sanitize_xml(content)
		master = bs(content, "xml")
		collection = master.BODY.IMPORTDATA.REQUESTDATA
		return collection

	def dump_processed_data(self, data):
		for key, value in data.items():
			f = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": key + ".json",
					"attached_to_doctype": self.doctype,
					"attached_to_name": self.name,
					"content": json.dumps(value),
					"is_private": True,
				}
			)
			try:
				f.insert(ignore_if_duplicate=True)
			except frappe.DuplicateEntryError:
				pass
			setattr(self, key, f.file_url)

	def set_account_defaults(self):
		self.default_cost_center, self.default_round_off_account = frappe.db.get_value(
			"Company", self.erpnext_company, ["cost_center", "round_off_account"]
		)
		self.default_warehouse = frappe.db.get_single_value("Stock Settings", "default_warehouse")

	def _process_master_data(self):
		def get_company_name(collection):
			return collection.find_all("REMOTECMPINFO.LIST")[0].REMOTECMPNAME.string.strip()

		def get_coa_customers_suppliers(collection):
			root_type_map = {
				"Application of Funds (Assets)": "Asset",
				"Expenses": "Expense",
				"Income": "Income",
				"Source of Funds (Liabilities)": "Liability",
			}
			roots = set(root_type_map.keys())
			accounts = list(get_groups(collection.find_all("GROUP"))) + list(
				get_ledgers(collection.find_all("LEDGER"))
			)
			children, parents = get_children_and_parent_dict(accounts)
			group_set = [acc[1] for acc in accounts if acc[2]]
			children, customers, suppliers = remove_parties(parents, children, group_set)

			try:
				coa = traverse({}, children, roots, roots, group_set)
			except RecursionError:
				self.log(
					_(
						"Error occured while parsing Chart of Accounts: Please make sure that no two accounts have the same name"
					)
				)

			for account in coa:
				coa[account]["root_type"] = root_type_map[account]

			return coa, customers, suppliers

		def get_groups(accounts):
			for account in accounts:
				if account["NAME"] in (self.tally_creditors_account, self.tally_debtors_account):
					yield get_parent(account), account["NAME"], 0
				else:
					yield get_parent(account), account["NAME"], 1

		def get_ledgers(accounts):
			for account in accounts:
				# If Ledger doesn't have PARENT field then don't create Account
				# For example "Profit & Loss A/c"
				if account.PARENT and account.PARENT.string:
					yield account.PARENT.string.strip(), account["NAME"], 0

		def get_parent(account):
			if account.PARENT and account.PARENT.string:
				return account.PARENT.string.strip()
			return {
				("Yes", "No"): "Application of Funds (Assets)",
				("Yes", "Yes"): "Expenses",
				("No", "Yes"): "Income",
				("No", "No"): "Source of Funds (Liabilities)",
			}[(account.ISDEEMEDPOSITIVE.string.strip(), account.ISREVENUE.string.strip())]

		def get_children_and_parent_dict(accounts):
			children, parents = {}, {}
			for parent, account, _is_group in accounts:
				if parent == account:
					continue  # prevent self-loop
				children.setdefault(parent, set()).add(account)
				parents.setdefault(account, set()).add(parent)
				# parents[account].update(parents.get(parent, []))
			return children, parents

		def remove_parties(parents, children, group_set):
			customers, suppliers = set(), set()
			for account in parents:
				found = False
				if self.tally_creditors_account in parents[account]:
					found = True
					if account not in group_set:
						suppliers.add(account)
				if self.tally_debtors_account in parents[account]:
					found = True
					if account not in group_set:
						customers.add(account)
				if found:
					children.pop(account, None)

			return children, customers, suppliers

		def traverse(tree, children, accounts, roots, group_set, visited=None):
			if visited is None:
				visited = set()

			for account in accounts:
				if account in visited:
					continue  # prevent infinite loop
				visited.add(account)
				if account in group_set or account in roots:
					if account in children:
						tree[account] = traverse(
							{},
							children,
							children[account],
							roots,
							group_set,
							visited.copy()
						)
					else:
						tree[account] = {"is_group": 1}
				else:
					tree[account] = {}
			return tree

		def get_parties_addresses(collection, customers, suppliers):
			parties, addresses = [], []
			for account in collection.find_all("LEDGER"):
				party_type = None
				links = []
				if account.NAME.string.strip() in customers:
					party_type = "Customer"
					parties.append(
						{
							"doctype": party_type,
							"customer_name": account.NAME.string.strip(),
							"tax_id": account.INCOMETAXNUMBER.string.strip()
							if account.INCOMETAXNUMBER
							else None,
							"customer_group": "All Customer Groups",
							"territory": "All Territories",
							"customer_type": "Individual",
						}
					)
					links.append({"link_doctype": party_type, "link_name": account["NAME"]})

				if account.NAME.string.strip() in suppliers:
					party_type = "Supplier"
					parties.append(
						{
							"doctype": party_type,
							"supplier_name": account.NAME.string.strip(),
							"pan": account.INCOMETAXNUMBER.string.strip()
							if account.INCOMETAXNUMBER
							else None,
							"supplier_group": "All Supplier Groups",
							"supplier_type": "Individual",
						}
					)
					links.append({"link_doctype": party_type, "link_name": account["NAME"]})

				if party_type:
					address = "\n".join([a.string.strip() for a in account.find_all("ADDRESS")])
					addresses.append(
						{
							"doctype": "Address",
							"address_line1": address[:140].strip(),
							"address_line2": address[140:].strip(),
							"country": account.COUNTRYNAME.string.strip() if account.COUNTRYNAME else None,
							"state": account.LEDSTATENAME.string.strip() if account.LEDSTATENAME else None,
							"gst_state": account.LEDSTATENAME.string.strip()
							if account.LEDSTATENAME
							else None,
							"pin_code": account.PINCODE.string.strip() if account.PINCODE else None,
							"mobile": account.LEDGERPHONE.string.strip() if account.LEDGERPHONE else None,
							"phone": account.LEDGERPHONE.string.strip() if account.LEDGERPHONE else None,
							"gstin": account.PARTYGSTIN.string.strip() if account.PARTYGSTIN else None,
							"links": links,
						}
					)
			return parties, addresses

		def get_stock_items_uoms(collection):
			uoms = []
			for uom in collection.find_all("UNIT"):
				uoms.append({"doctype": "UOM", "uom_name": uom.NAME.string.strip()})

			items = []
			for item in collection.find_all("STOCKITEM"):
				stock_uom = item.BASEUNITS.string.strip() if item.BASEUNITS else self.default_uom
				items.append(
					{
						"doctype": "Item",
						"item_code": item.NAME.string.strip(),
						"stock_uom": stock_uom.strip(),
						"is_stock_item": 0,
						"item_group": "All Item Groups",
						"item_defaults": [{"company": self.erpnext_company}],
					}
				)

			return items, uoms

		try:
			self.publish("Process Master Data", _("Reading Uploaded File"), 1, 5)
			collection = self.get_collection(self.master_data)
			company = get_company_name(collection)
			self.tally_company = company
			self.erpnext_company = company

			self.publish("Process Master Data", _("Processing Chart of Accounts and Parties"), 2, 5)
			chart_of_accounts, customers, suppliers = get_coa_customers_suppliers(collection)

			self.publish("Process Master Data", _("Processing Party Addresses"), 3, 5)
			parties, addresses = get_parties_addresses(collection, customers, suppliers)

			self.publish("Process Master Data", _("Processing Items and UOMs"), 4, 5)
			items, uoms = get_stock_items_uoms(collection)
			data = {
				"chart_of_accounts": chart_of_accounts,
				"parties": parties,
				"addresses": addresses,
				"items": items,
				"uoms": uoms,
			}

			self.publish("Process Master Data", _("Done"), 5, 5)
			self.dump_processed_data(data)

			self.is_master_data_processed = 1

		except Exception:
			self.publish("Process Master Data", _("Process Failed"), -1, 5)
			self.log()

		finally:
			self.set_status()

	def publish(self, title, message, count, total):
		frappe.publish_realtime(
			"tally_migration_progress_update",
			{"title": title, "message": message, "count": count, "total": total},
			user=self.modified_by,
		)

	def _import_master_data(self):
		def create_company_and_coa(coa_file_url):
			coa_file = frappe.get_doc("File", {"file_url": coa_file_url})
			frappe.local.flags.ignore_chart_of_accounts = True

			try:
				company = frappe.get_doc(
					{
						"doctype": "Company",
						"company_name": self.erpnext_company,
						"default_currency": "INR",
						"enable_perpetual_inventory": 0,
					}
				).insert()
			except frappe.DuplicateEntryError:
				company = frappe.get_doc("Company", self.erpnext_company)
				unset_existing_data(self.erpnext_company)

			frappe.local.flags.ignore_chart_of_accounts = False
			create_charts(company.name, custom_chart=json.loads(coa_file.get_content()))
			company.create_default_warehouses()

		def create_parties_and_addresses(parties_file_url, addresses_file_url):
			parties_file = frappe.get_doc("File", {"file_url": parties_file_url})
			for party in json.loads(parties_file.get_content()):
				party.pop("customer_group", None) 
				party.pop("supplier_group", None) 
				try:
					party_doc = frappe.get_doc(party)
					party_doc.insert()
				except Exception:
					self.log(party_doc)
			addresses_file = frappe.get_doc("File", {"file_url": addresses_file_url})
			for address in json.loads(addresses_file.get_content()):
				try:
					address_doc = frappe.get_doc(address)
					address_doc.insert(ignore_mandatory=True)
				except Exception:
					self.log(address_doc)

		def create_items_uoms(items_file_url, uoms_file_url):
			uoms_file = frappe.get_doc("File", {"file_url": uoms_file_url})
			for uom in json.loads(uoms_file.get_content()):
				if not frappe.db.exists(uom):
					try:
						uom_doc = frappe.get_doc(uom)
						uom_doc.insert()
					except Exception:
						self.log(uom_doc)

			items_file = frappe.get_doc("File", {"file_url": items_file_url})
			for item in json.loads(items_file.get_content()):
				try:
					item_doc = frappe.get_doc(item)
					item_doc.insert()
				except Exception:
					self.log(item_doc)

		try:
			self.publish("Import Master Data", _("Creating Company and Importing Chart of Accounts"), 1, 4)
			create_company_and_coa(self.chart_of_accounts)

			self.publish("Import Master Data", _("Importing Parties and Addresses"), 2, 4)
			create_parties_and_addresses(self.parties, self.addresses)

			self.publish("Import Master Data", _("Importing Items and UOMs"), 3, 4)
			create_items_uoms(self.items, self.uoms)

			self.publish("Import Master Data", _("Done"), 4, 4)

			self.set_account_defaults()
			self.is_master_data_imported = 1
			frappe.db.commit()  # nosemgrep

		except Exception:
			self.publish("Import Master Data", _("Process Failed"), -1, 5)
			frappe.db.rollback()
			self.log()

		finally:
			self.set_status()

	def _setup_branch_mapping(self):
		"""Return a BranchMap from this migration's "Cost Centre to Branch Mapping" and
		"Default Branch" fields, or None when branch tagging is not wanted / not possible.

		The mapping is migration-only input: nothing is added to the Branch records, and
		not every Tally cost centre needs a Branch (unlisted ones use the default)."""
		if not (self.branch_mapping or self.default_branch):
			return None
		if not frappe.get_meta("Journal Entry Account").has_field("branch"):
			return None
		branch_map = BranchMap.from_text(self.branch_mapping, self.default_branch)
		unknown = sorted(b for b in branch_map.branches() if not frappe.db.exists("Branch", b))
		if unknown:
			frappe.throw(_("Branch not found: {0}. Create it first or fix the mapping.").format(", ".join(unknown)))
		return branch_map if branch_map else None

	def _attach_report(self, file_name, content):
		"""Attach a text report (e.g. the cost-centre coverage CSV) to this document."""
		frappe.get_doc(
			{
				"doctype": "File",
				"file_name": file_name,
				"attached_to_doctype": self.doctype,
				"attached_to_name": self.name,
				"content": content,
				"is_private": True,
			}
		).insert(ignore_if_duplicate=True)

	def _process_day_book_data(self):
		# Cost-centre -> Branch map (None => branch tagging not set up) and the coverage
		# check that flags ledgers tagged on only some of their lines.
		try:
			branch_map = self._setup_branch_mapping()
		except Exception:
			# e.g. a mapping that names a Branch that does not exist: fail the step visibly
			self.publish("Process Day Book Data", _("Process Failed"), -1, 5)
			self.log()
			self.set_status()
			return
		coverage = CoverageStats()
		unmapped_cost_centres = set()
		# Voucher types that map to Sales / Purchase Invoice: Tally's standard types plus the lists
		# typed on this document ("Voucher Type Mapping"), so a new type needs no code change.
		SALES_VOUCHER_TYPES, PURCHASE_VOUCHER_TYPES = voucher_type_sets(
			self.sales_voucher_types, self.purchase_voucher_types
		)
		type_stats = VoucherTypeStats()
		# Voucher types that map to Purchase Order
		PURCHASE_ORDER_TYPES = ["Purchase Order"]
		# Everything else → Journal Entry
		# (Journal, Contra, Receipt, Payment, BANK PAYMENT, CASH PAYMENT,
		#  UPI RECEIPT, CASH RECEIPT, BANK RECEIPT, CARD RECEIPT,
		#  Stock Journal, Memorandum, etc.)

		def get_vouchers(collection):
			vouchers = []
			for voucher in collection.find_all("VOUCHER"):
				if voucher.ISCANCELLED.string.strip() == "Yes":
					continue
				# Optional vouchers are memoranda in Tally (not posted to the books); Delivery Notes are inventory-only
				if voucher.ISOPTIONAL and voucher.ISOPTIONAL.string and voucher.ISOPTIONAL.string.strip() == "Yes":
					continue
				vtype = voucher.VOUCHERTYPENAME.string.strip()
				if vtype == "Delivery Note":
					continue
				coverage.add(voucher)
				if branch_map:
					unmapped_cost_centres.update(branch_map.unmapped(voucher_allocations(voucher)))
				inventory_entries = (
					voucher.find_all("INVENTORYENTRIES.LIST")
					+ voucher.find_all("ALLINVENTORYENTRIES.LIST")
					+ voucher.find_all("INVENTORYENTRIESIN.LIST")
					+ voucher.find_all("INVENTORYENTRIESOUT.LIST")
					+ voucher.find_all("INVENTORYALLOCATIONS.LIST")
				)
				if (vtype in SALES_VOUCHER_TYPES or vtype in PURCHASE_VOUCHER_TYPES) and inventory_entries:
					function = voucher_to_invoice
				elif vtype in PURCHASE_ORDER_TYPES:
					function = voucher_to_purchase_order
				else:
					function = voucher_to_journal_entry
				if function is voucher_to_invoice:
					destination = "Sales Invoice" if vtype in SALES_VOUCHER_TYPES else "Purchase Invoice"
				elif function is voucher_to_purchase_order:
					destination = "Purchase Order"
				else:
					destination = "Journal Entry"
				type_stats.add(vtype, destination, bool(inventory_entries))
				try:
					processed_voucher = function(voucher)
					if processed_voucher:
						vouchers.append(processed_voucher)
					frappe.db.commit()
				except Exception:
					frappe.db.rollback()
					self.log(voucher)
			return vouchers

		def voucher_to_journal_entry(voucher):
			accounts = []
			ledger_entries = voucher.find_all("ALLLEDGERENTRIES.LIST") + voucher.find_all(
				"LEDGERENTRIES.LIST"
			)
			for entry in ledger_entries:
				account = {
					"account": encode_company_abbr(entry.LEDGERNAME.string.strip(), self.erpnext_company),
					"cost_center": self.default_cost_center,
				}
				if branch_map:
					account["branch"] = branch_map.for_entry(entry)
				if entry.ISPARTYLEDGER.string.strip() == "Yes" or not frappe.db.exists("Account", account["account"]):
					party_details = get_party(entry.LEDGERNAME.string.strip())
					if party_details:
						party_type, party_account = party_details
						account["party_type"] = party_type
						account["account"] = party_account
						account["party"] = entry.LEDGERNAME.string.strip()
				amount = Decimal(entry.AMOUNT.string.strip())
				# FIX 5 (G3 — ISDEEMEDPOSITIVE): In Tally Journal vouchers the AMOUNT
				# sign alone is unreliable for party ledger entries because Tally uses
				# a different sign convention for Journal vs Purchase/Payment types.
				# ISDEEMEDPOSITIVE on the entry is the authoritative side indicator:
				#   "Yes" = this entry is a DEBIT  (asset / expense side)
				#   "No"  = this entry is a CREDIT (liability / income side)
				# Fall back to AMOUNT-sign when the tag is absent (Payment/Receipt/Sales
				# vouchers that don't carry ISDEEMEDPOSITIVE per entry).
				deemed = entry.ISDEEMEDPOSITIVE
				if deemed and deemed.string and deemed.string.strip() in ("Yes", "No"):
					if deemed.string.strip() == "Yes":
						account["debit_in_account_currency"] = str(abs(amount))
					else:
						account["credit_in_account_currency"] = str(abs(amount))
				elif amount > 0:
					account["credit_in_account_currency"] = str(abs(amount))
				else:
					account["debit_in_account_currency"] = str(abs(amount))
				accounts.append(account)

			journal_entry = {
				"doctype": "Journal Entry",
				"tally_guid": voucher.GUID.string.strip(),
				"tally_voucher_no": voucher.VOUCHERNUMBER.string.strip() if voucher.VOUCHERNUMBER else "",
				"posting_date": voucher.DATE.string.strip(),
				"company": self.erpnext_company,
				"accounts": accounts,
			}
			return journal_entry

		def voucher_to_purchase_order(voucher):
			inventory_entries = (
				voucher.find_all("INVENTORYENTRIES.LIST")
				+ voucher.find_all("ALLINVENTORYENTRIES.LIST")
				+ voucher.find_all("INVENTORYENTRIESIN.LIST")
				+ voucher.find_all("INVENTORYENTRIESOUT.LIST")
				+ voucher.find_all("INVENTORYALLOCATIONS.LIST")
			)
			items = []
			for entry in inventory_entries:
				try:
					qty_str, uom = entry.ACTUALQTY.string.strip().split()
					rate_str = entry.RATE.string.strip().split("/")[0]
					items.append({
						"item_code": entry.STOCKITEMNAME.string.strip(),
						"description": entry.STOCKITEMNAME.string.strip(),
						"qty": qty_str.strip(),
						"uom": uom.strip(),
						"rate": rate_str,
						"conversion_factor": 1,
						"schedule_date": voucher.DATE.string.strip(),
					})
				except Exception:
					pass
			if not items:
				return None
			return {
				"doctype": "Purchase Order",
				"supplier": get_party_name(voucher),
				"tally_guid": voucher.GUID.string.strip(),
				"tally_voucher_no": voucher.VOUCHERNUMBER.string.strip() if voucher.VOUCHERNUMBER else "",
				"transaction_date": voucher.DATE.string.strip(),
				"schedule_date": voucher.DATE.string.strip(),
				"items": items,
				"company": self.erpnext_company,
				"currency": "INR",
				"set_posting_time": 1,
			}

		def get_party_name(voucher):
			# PARTYNAME is the free-text name typed on the invoice; PARTYLEDGERNAME is the actual
			# Tally ledger (the master). Use the ledger so the party matches the imported masters.
			if voucher.PARTYLEDGERNAME and voucher.PARTYLEDGERNAME.string and voucher.PARTYLEDGERNAME.string.strip():
				return voucher.PARTYLEDGERNAME.string.strip()
			return voucher.PARTYNAME.string.strip() if voucher.PARTYNAME and voucher.PARTYNAME.string else ""

		def voucher_to_invoice(voucher):
			vtype = voucher.VOUCHERTYPENAME.string.strip()
			if vtype in SALES_VOUCHER_TYPES:
				doctype = "Sales Invoice"
				party_field = "customer"
				account_field = "debit_to"
				account_name = encode_company_abbr(self.tally_debtors_account, self.erpnext_company)
				price_list_field = "selling_price_list"
			elif vtype in PURCHASE_VOUCHER_TYPES:
				doctype = "Purchase Invoice"
				party_field = "supplier"
				account_field = "credit_to"
				account_name = encode_company_abbr(self.tally_creditors_account, self.erpnext_company)
				price_list_field = "buying_price_list"
			else:
				return

			invoice = {
				"doctype": doctype,
				party_field: get_party_name(voucher),
				"tally_guid": voucher.GUID.string.strip(),
				"tally_voucher_no": voucher.VOUCHERNUMBER.string.strip() if voucher.VOUCHERNUMBER else "",
				"posting_date": voucher.DATE.string.strip(),
				"due_date": voucher.DATE.string.strip(),
				"items": get_voucher_items(voucher, doctype),
				"taxes": get_voucher_taxes(voucher, doctype),
				account_field: account_name,
				price_list_field: "Tally Price List",
				"set_posting_time": 1,
				"disable_rounded_total": 1,
				"company": self.erpnext_company,
			}
			if branch_map:
				# Branch = the cost centre carrying most of the voucher's P&L-side amount
				# (party lines excluded); untagged vouchers fall to the default branch.
				branch = branch_map.for_voucher(voucher)
				invoice["branch"] = branch
				for row in invoice["items"] + invoice["taxes"]:
					row["branch"] = branch
			if vtype in ("Debit Note", "Credit Note"):
				# Returns: Tally records them as separate voucher types; ERPNext needs is_return + negative qty
				invoice["is_return"] = 1
				for item in invoice["items"]:
					item["qty"] = -abs(float(item["qty"]))
			return invoice

		def get_voucher_items(voucher, doctype):
			inventory_entries = (
				voucher.find_all("INVENTORYENTRIES.LIST")
				+ voucher.find_all("ALLINVENTORYENTRIES.LIST")
				+ voucher.find_all("INVENTORYENTRIESIN.LIST")
				+ voucher.find_all("INVENTORYENTRIESOUT.LIST")
				+ voucher.find_all("INVENTORYALLOCATIONS.LIST")
			)
			if doctype == "Sales Invoice":
				account_field = "income_account"
			elif doctype == "Purchase Invoice":
				account_field = "expense_account"
			items = []
			for entry in inventory_entries:
				# ACTUALQTY can be missing on some Tally voucher types — skip the entry
				if not entry.ACTUALQTY or not entry.ACTUALQTY.string:
					continue
				qty, uom = entry.ACTUALQTY.string.strip().split()
				# RATE format: "34700.00/Nos" — take the numeric part
				rate_str = ""
				if entry.RATE and entry.RATE.string:
					rate_str = entry.RATE.string.strip().split("/")[0]
				# Try ACCOUNTINGALLOCATIONS.LIST first, fall back to GSTLEDGERSOURCE
				acct_allocs = entry.find_all("ACCOUNTINGALLOCATIONS.LIST")
				if acct_allocs:
					ledger_name = acct_allocs[0].LEDGERNAME.string.strip()
				elif entry.GSTLEDGERSOURCE:
					ledger_name = entry.GSTLEDGERSOURCE.string.strip()
				else:
					ledger_name = self.tally_creditors_account if doctype == "Purchase Invoice" else self.tally_debtors_account
				items.append(
					{
						"item_code": entry.STOCKITEMNAME.string.strip(),
						"description": entry.STOCKITEMNAME.string.strip(),
						"qty": qty.strip(),
						"uom": uom.strip(),
						"conversion_factor": 1,
						"rate": rate_str,
						"price_list_rate": rate_str,
						"cost_center": self.default_cost_center,
						"warehouse": self.default_warehouse,
						account_field: encode_company_abbr(
							ledger_name,
							self.erpnext_company,
						),
					}
				)
			return items

		def get_voucher_taxes(voucher, doctype=None):
			ledger_entries = voucher.find_all("ALLLEDGERENTRIES.LIST") + voucher.find_all(
				"LEDGERENTRIES.LIST"
			)
			taxes = []
			for entry in ledger_entries:
				if entry.ISPARTYLEDGER.string.strip() == "No":
					# Zero-value lines (e.g. Rounding Off) carry no AMOUNT tag; skip them instead of failing the whole voucher
					if not entry.AMOUNT or not entry.AMOUNT.string or not entry.AMOUNT.string.strip():
						continue
					tax_account = encode_company_abbr(entry.LEDGERNAME.string.strip(), self.erpnext_company)
					amount = entry.AMOUNT.string.strip()
					if doctype == "Purchase Invoice":
						# Tally stores purchase-side debits (input GST, rounding) as negative and the
						# purchase ledger itself is the item value already carried by the item rows.
						if entry.LEDGERNAME.string.strip().upper().startswith("PURCHASE"):
							continue
						amount = str(-float(amount))
					taxes.append(
						{
							"charge_type": "Actual",
							"account_head": tax_account,
							"description": tax_account,
							"tax_amount": amount,
							"cost_center": self.default_cost_center,
						}
					)
			return taxes

		def get_party(party):
			# A name can exist as both Supplier and Customer (a Tally ledger used on both sides).
			# The older record reflects the ledger's own group in Tally, so prefer it.
			sup = frappe.db.get_value("Supplier", {"supplier_name": party}, "creation")
			cus = frappe.db.get_value("Customer", {"customer_name": party}, "creation")
			if sup and (not cus or sup <= cus):
				return "Supplier", encode_company_abbr(self.tally_creditors_account, self.erpnext_company)
			elif cus:
				return "Customer", encode_company_abbr(self.tally_debtors_account, self.erpnext_company)

		try:
			self.publish("Process Day Book Data", _("Reading Uploaded File"), 1, 3)
			collection = self.get_collection(self.day_book_data)

			self.publish("Process Day Book Data", _("Processing Vouchers"), 2, 3)
			vouchers = get_vouchers(collection)

			try:
				self._attach_report("cost_centre_coverage.csv", coverage.to_csv())
			except Exception:
				# the report is informational - never fail the processing step over it
				frappe.log_error(title="Tally Migration: coverage report not attached")
			try:
				self._attach_report("voucher_type_summary.csv", type_stats.to_csv())
			except Exception:
				frappe.log_error(title="Tally Migration: voucher type report not attached")
			flagged_types = type_stats.flagged()
			if flagged_types:
				self.publish(
					"Process Day Book Data",
					_("Voucher types with stock lines imported as Journal Entry (add to Sales/Purchase Voucher "
					  "Types if they should be invoices): {0}").format(", ".join(flagged_types)),
					2, 3,
				)
			summary = coverage.summary()
			if summary["mixed_ledgers"]:
				self.publish(
					"Process Day Book Data",
					_("{0} ledger(s) are tagged with a cost centre on only some lines "
					  "(untagged amount {1}) - see cost_centre_coverage.csv").format(
						summary["mixed_ledgers"], round(summary["mixed_untagged_amount"], 2)),
					2, 3,
				)
			if unmapped_cost_centres:
				self.publish(
					"Process Day Book Data",
					_("Cost centres not mapped to any branch (tagged to the default branch): {0}").format(
						", ".join(sorted(unmapped_cost_centres))),
					2, 3,
				)
			if not branch_map:
				self.publish(
					"Process Day Book Data",
					_("Branch tagging skipped: create the Branch accounting dimension and "
					  "set the Cost Centre to Branch Mapping / Default Branch on this document."),
					2, 3,
				)

			self.publish("Process Day Book Data", _("Done"), 3, 3)
			self.dump_processed_data({"vouchers": vouchers})

			self.is_day_book_data_processed = 1

		except Exception:
			self.publish("Process Day Book Data", _("Process Failed"), -1, 5)
			self.log()

		finally:
			self.set_status()

	def _import_day_book_data(self):
		def create_fiscal_years(vouchers):
			from frappe.utils.data import add_years, getdate

			earliest_date = getdate(min(
				voucher.get("posting_date") or voucher.get("transaction_date")
				for voucher in vouchers
			))
			oldest_year = frappe.get_all(
				"Fiscal Year", fields=["year_start_date", "year_end_date"], order_by="year_start_date"
			)[0]
			while earliest_date < oldest_year.year_start_date:
				new_year = frappe.get_doc({"doctype": "Fiscal Year"})
				new_year.year_start_date = add_years(oldest_year.year_start_date, -1)
				new_year.year_end_date = add_years(oldest_year.year_end_date, -1)
				if new_year.year_start_date.year == new_year.year_end_date.year:
					new_year.year = new_year.year_start_date.year
				else:
					new_year.year = f"{new_year.year_start_date.year}-{new_year.year_end_date.year}"
				new_year.save()
				oldest_year = new_year

		def create_custom_fields():
			_create_custom_fields(
				{
					("Journal Entry", "Purchase Invoice", "Sales Invoice", "Purchase Order"): [
						{
							"fieldtype": "Data",
							"fieldname": "tally_guid",
							"read_only": 1,
							"label": "Tally GUID",
						},
						{
							"fieldtype": "Data",
							"fieldname": "tally_voucher_no",
							"read_only": 1,
							"label": "Tally Voucher Number",
						},
					]
				}
			)

		def create_price_list():
			if not frappe.db.exists("Price List", "Tally Price List"):
				frappe.get_doc(
					{
						"doctype": "Price List",
						"price_list_name": "Tally Price List",
						"selling": 1,
						"buying": 1,
						"enabled": 1,
						"currency": "INR",
					}
				).insert()

		try:
			frappe.db.set_value(
				"Account",
				encode_company_abbr(self.tally_creditors_account, self.erpnext_company),
				"account_type",
				"Payable",
			)
			frappe.db.set_value(
				"Account",
				encode_company_abbr(self.tally_debtors_account, self.erpnext_company),
				"account_type",
				"Receivable",
			)
			frappe.db.set_value(
				"Company", self.erpnext_company, "round_off_account", self.default_round_off_account
			)

			vouchers_file = frappe.get_doc("File", {"file_url": self.vouchers})
			vouchers = json.loads(vouchers_file.get_content())

			create_fiscal_years(vouchers)
			create_price_list()
			create_custom_fields()

			total = len(vouchers)
			is_last = False

			for index in range(0, total, VOUCHER_CHUNK_SIZE):
				if index + VOUCHER_CHUNK_SIZE >= total:
					is_last = True
				frappe.enqueue_doc(
					self.doctype,
					self.name,
					"_import_vouchers",
					queue="long",
					timeout=3600,
					start=index,
					total=total,
					is_last=is_last,
				)

		except Exception:
			self.log()

		finally:
			self.set_status()

	def _import_vouchers(self, start, total, is_last=False):
		frappe.flags.in_migrate = True
		vouchers_file = frappe.get_doc("File", {"file_url": self.vouchers})
		vouchers = json.loads(vouchers_file.get_content())
		chunk = vouchers[start : start + VOUCHER_CHUNK_SIZE]

		for index, voucher in enumerate(chunk, start=start):
			try:
				doctype = voucher.get("doctype")
				tally_guid = voucher.get("tally_guid", "")
				tally_voucher_no = voucher.get("tally_voucher_no", "")
				posting_date = voucher.get("posting_date") or voucher.get("transaction_date", "")

				# Dup check: tally_guid is the primary key (Tally GUIDs are globally unique).
				# Fall back to (doctype + voucher_no + date) for records missing a guid.
				already_exists = False
				if tally_guid:
					already_exists = bool(
						frappe.db.exists(doctype, {"tally_guid": tally_guid})
					)
				elif tally_voucher_no and posting_date:
					already_exists = bool(
						frappe.db.exists(doctype, {
							"tally_voucher_no": tally_voucher_no,
							"posting_date": posting_date,
						})
					)

				if already_exists:
					self.publish("Importing Vouchers", _("{} of {}").format(index, total), index, total)
					continue

				voucher_doc = frappe.get_doc(voucher)
				voucher_doc.insert()
				voucher_doc.submit()
				self.publish("Importing Vouchers", _("{} of {}").format(index, total), index, total)
				frappe.db.commit()
			except Exception:
				frappe.db.rollback()
				self.log(voucher_doc)

		if is_last:
			frappe.db.set_value(self.doctype, self.name, {
				"status": "",
				"is_day_book_data_imported": 1,
			})
			# Keep Price List enabled so re-imports don't fail on stock PIs
			# frappe.db.set_value("Price List", "Tally Price List", "enabled", 0)
		frappe.flags.in_migrate = False

	@frappe.whitelist()
	def process_master_data(self):
		self.set_status("Processing Master Data")
		frappe.enqueue_doc(self.doctype, self.name, "_process_master_data", queue="long", timeout=3600)

	@frappe.whitelist()
	def import_master_data(self):
		self.set_status("Importing Master Data")
		frappe.enqueue_doc(self.doctype, self.name, "_import_master_data", queue="long", timeout=3600)

	@frappe.whitelist()
	def process_day_book_data(self):
		self.set_status("Processing Day Book Data")
		frappe.enqueue_doc(self.doctype, self.name, "_process_day_book_data", queue="long", timeout=3600)

	@frappe.whitelist()
	def import_day_book_data(self):
		self.set_status("Importing Day Book Data")
		frappe.enqueue_doc(self.doctype, self.name, "_import_day_book_data", queue="long", timeout=3600)

	@frappe.whitelist()
	def run_pre_import_patches(self):
		"""
		Run all known patches on the vouchers JSON and validate readiness for import.

		Generic patches applied automatically:
		  1. Party ledger lines used directly as accounts → mapped to Debtors/Creditors + party fields
		  2. Case-insensitive account name mismatch → corrected to the actual DB name
		  3. Accounts that resolve to a group account → flagged for manual fix
		  4. Imbalanced JEs where diff/2 matches a single non-party credit line → auto-swapped to debit
		  5. Accounts with account_type=Payable/Receivable but no party → warned

		Validation checks:
		  - India Compliance settings (HSN validation, mandatory supplier invoice no, Redis cache flush)
		  - Company Address with GSTIN present
		  - All remaining missing accounts / group accounts → reported as blocking
		  - All missing customers / suppliers → reported as blocking
		  - Any still-imbalanced JEs → reported as warnings

		Returns a report dict: {patched, settings_fixed, blocking, warnings}
		Saves the patched vouchers file when any voucher was modified.
		"""
		if not self.vouchers:
			frappe.throw(_("Process Day Book Data first to generate the vouchers file."))

		company  = self.erpnext_company
		abbr     = frappe.db.get_value("Company", company, "abbr") or ""
		abbr_pat = re.compile(r"\s*-\s*" + re.escape(abbr) + r"$")

		report = {
			"patched":       {"vouchers_modified": 0, "lines_modified": 0},
			"settings_fixed": [],
			"blocking":      [],
			"warnings":      [],
		}

		# ── 1. India Compliance settings ────────────────────────────────────────
		if frappe.db.exists("DocType", "GST Settings"):
			gst = frappe.db.get_singles_dict("GST Settings")
			if gst.get("validate_hsn_code"):
				frappe.db.set_single_value("GST Settings", "validate_hsn_code", 0)
				report["settings_fixed"].append("Disabled GST HSN/SAC code validation")
			if gst.get("require_supplier_invoice_no"):
				frappe.db.set_single_value("GST Settings", "require_supplier_invoice_no", 0)
				report["settings_fixed"].append("Disabled mandatory Supplier Invoice No")
		if report["settings_fixed"]:
			frappe.clear_cache()
			report["settings_fixed"].append("Flushed Redis cache")

		# ── 2. Company Address with GSTIN ────────────────────────────────────────
		has_address = frappe.db.sql("""
			SELECT dl.parent FROM `tabDynamic Link` dl
			JOIN `tabAddress` a ON a.name = dl.parent
			WHERE dl.link_doctype = 'Company'
			  AND dl.link_name   = %s
			  AND a.gstin IS NOT NULL
			  AND a.gstin != ''
			LIMIT 1
		""", company)
		if not has_address:
			report["blocking"].append(
				f"Company Address with GSTIN not found for '{company}'. "
				"Create an address linked to the company with the GSTIN filled in "
				"(Accounting → Company → Address & Contacts → New Address)."
			)

		# ── 3. Build account / party lookup tables ───────────────────────────────
		# accounts_by_name: exact name → {is_group, account_type}
		accounts_by_name = {}
		# accounts_lower: lowercase name → exact name  (for case-insensitive resolution)
		accounts_lower   = {}
		for r in frappe.get_all(
			"Account",
			filters={"company": company},
			fields=["name", "is_group", "account_type"],
		):
			accounts_by_name[r.name] = r
			accounts_lower[r.name.lower()] = r.name

		all_customers = set(frappe.get_all("Customer", pluck="name"))
		all_suppliers = set(frappe.get_all("Supplier", pluck="name"))

		debtors_acct   = encode_company_abbr(self.tally_debtors_account,   company)
		creditors_acct = encode_company_abbr(self.tally_creditors_account, company)

		# ── 4. Walk every voucher ────────────────────────────────────────────────
		vouchers_file = frappe.get_doc("File", {"file_url": self.vouchers})
		vouchers      = json.loads(vouchers_file.get_content())

		# Accumulators for the report
		missing_accounts  = {}   # account_name → count
		group_accounts    = {}   # account_name → count
		missing_customers = {}   # name → count
		missing_suppliers = {}   # name → count
		imbalanced_jes    = []   # {voucher_no, date, diff}
		payable_no_party  = set()
		modified_count    = 0
		line_mod_count    = 0

		for v in vouchers:
			v_changed = False

			for acc in v.get("accounts", []):
				account = acc.get("account") or ""
				if not account:
					continue

				# ── Exact match ────────────────────────────────────────────────
				if account in accounts_by_name:
					info = accounts_by_name[account]
					if info.is_group:
						group_accounts[account] = group_accounts.get(account, 0) + 1
					if info.account_type in ("Payable", "Receivable") and not acc.get("party"):
						payable_no_party.add(account)
					continue  # no patch needed

				# ── Account not in ERPNext — try to resolve ────────────────────
				raw_name = abbr_pat.sub("", account).strip()   # strip " - ABR"

				# A: Party ledger accidentally kept as an account name
				if raw_name in all_customers:
					acc["account"]    = debtors_acct
					acc["party_type"] = "Customer"
					acc["party"]      = raw_name
					v_changed  = True
					line_mod_count += 1
					continue
				if raw_name in all_suppliers:
					acc["account"]    = creditors_acct
					acc["party_type"] = "Supplier"
					acc["party"]      = raw_name
					v_changed  = True
					line_mod_count += 1
					continue

				# B: Case-insensitive match against existing accounts
				matched_name = accounts_lower.get(account.lower())
				if matched_name:
					matched_info = accounts_by_name[matched_name]
					if matched_info.is_group:
						# The case-insensitive hit is a group — that's the group-account bug
						group_accounts[account] = group_accounts.get(account, 0) + 1
					else:
						# Harmless case difference — fix it in the JSON
						acc["account"] = matched_name
						v_changed  = True
						line_mod_count += 1
					continue

				# C: Still unresolved → flag as missing
				missing_accounts[account] = missing_accounts.get(account, 0) + 1

			# ── Check party references ─────────────────────────────────────────
			for acc in v.get("accounts", []):
				pt    = acc.get("party_type", "")
				party = acc.get("party", "")
				if not party:
					continue
				if pt == "Customer" and party not in all_customers:
					missing_customers[party] = missing_customers.get(party, 0) + 1
				elif pt == "Supplier" and party not in all_suppliers:
					missing_suppliers[party] = missing_suppliers.get(party, 0) + 1

			# ── JE balance check + auto-fix ────────────────────────────────────
			if v.get("doctype") == "Journal Entry":
				total_dr = sum(float(a.get("debit_in_account_currency",  0) or 0) for a in v.get("accounts", []))
				total_cr = sum(float(a.get("credit_in_account_currency", 0) or 0) for a in v.get("accounts", []))
				diff = round(total_dr - total_cr, 2)
				if diff != 0:
					# Auto-fix: CR > DR (diff < 0) and exactly one non-party credit line = diff/2
					if diff < 0:
						target = round(abs(diff) / 2, 2)
						fixed  = False
						for acc in v.get("accounts", []):
							if acc.get("party"):
								continue
							cr_val = round(float(acc.get("credit_in_account_currency", 0) or 0), 2)
							if cr_val == target:
								acc["debit_in_account_currency"]  = acc["credit_in_account_currency"]
								acc["credit_in_account_currency"] = "0"
								v_changed      = True
								line_mod_count += 1
								fixed = True
								break
						if not fixed:
							imbalanced_jes.append({
								"vno":  v.get("tally_voucher_no", "?"),
								"date": v.get("posting_date", "?"),
								"diff": diff,
							})
					else:
						# DR > CR — can't auto-fix, needs manual inspection
						imbalanced_jes.append({
							"vno":  v.get("tally_voucher_no", "?"),
							"date": v.get("posting_date", "?"),
							"diff": diff,
						})

			if v_changed:
				modified_count += 1

		# ── 5. Save if anything changed ──────────────────────────────────────────
		if modified_count > 0:
			with open(vouchers_file.get_full_path(), "w") as fh:
				json.dump(vouchers, fh)

		report["patched"]["vouchers_modified"] = modified_count
		report["patched"]["lines_modified"]    = line_mod_count

		# ── 6. Compile blocking issues ───────────────────────────────────────────
		if missing_accounts:
			for acct, cnt in sorted(missing_accounts.items(), key=lambda x: -x[1]):
				report["blocking"].append(
					f"Missing account: '{acct}' — {cnt} line(s). Create this account in the Chart of Accounts."
				)
		if group_accounts:
			for acct, cnt in sorted(group_accounts.items(), key=lambda x: -x[1]):
				report["blocking"].append(
					f"Group account: '{acct}' — {cnt} line(s). Create a leaf (non-group) account under it, "
					"then re-run patches so the JSON is updated."
				)
		if missing_customers:
			names = ", ".join(sorted(missing_customers.keys()))
			report["blocking"].append(
				f"{len(missing_customers)} missing customer(s): {names}"
			)
		if missing_suppliers:
			names = ", ".join(sorted(missing_suppliers.keys()))
			report["blocking"].append(
				f"{len(missing_suppliers)} missing supplier(s): {names}"
			)

		# ── 7. Compile warnings ──────────────────────────────────────────────────
		for acct in sorted(payable_no_party):
			report["warnings"].append(
				f"Account '{acct}' has account_type=Payable/Receivable but some lines have no party — "
				"those lines will fail on import. Clear the account_type or add party fields."
			)
		for item in imbalanced_jes:
			report["warnings"].append(
				f"Imbalanced JE #{item['vno']} ({item['date']}): DR−CR = {item['diff']:.2f} — "
				"could not auto-fix; inspect this voucher manually."
			)

		return report

	# ── Reconciliation ──────────────────────────────────────────────────────────

	@frappe.whitelist()
	def run_reconciliation(self):
		"""
		Compare a Tally Trial Balance XML against ERPNext GL entries.

		Matching strategy
		-----------------
		1. Customer/supplier ledgers in Tally → aggregated into Debtors/Creditors
		   (individual party balances in Tally never have a 1:1 ERPNext account)
		2. All other Tally ledgers → try  ``{tally_name} - {abbr}``  (exact),
		   then case-insensitive.
		3. ERPNext accounts not matched in Tally → reported as "no_tally".

		Returns
		-------
		{
		  "rows": [...],        # list of comparison dicts (sorted worst→best)
		  "summary": {...},     # counts per status category
		  "period": {...},      # from/to dates used for ERPNext GL pull
		}
		"""
		if not self.tally_trial_balance:
			frappe.throw(_("Upload a Tally Trial Balance XML first."))

		company = self.erpnext_company
		abbr    = frappe.db.get_value("Company", company, "abbr") or ""

		# ── 1. Parse Tally Trial Balance ─────────────────────────────────────
		tally_ledgers = self._parse_tally_trial_balance()
		if not tally_ledgers:
			frappe.throw(
				_("Could not read any ledger balances from the uploaded XML. "
				  "Make sure you exported Trial Balance (not Day Book) from TallyPrime, "
				  "with format XML / UTF-16.")
			)

		# ── 2. ERPNext GL balances (whole lifetime — matches the trial balance) ─
		period = frappe.db.sql("""
			SELECT MIN(posting_date) AS from_date, MAX(posting_date) AS to_date
			FROM `tabGL Entry`
			WHERE company = %s AND is_cancelled = 0
		""", company, as_dict=True)[0]

		erp_balances = {}   # account_name → net_dr (positive=Dr, negative=Cr)
		for r in frappe.db.sql("""
			SELECT account, ROUND(SUM(debit - credit), 2) AS net_dr
			FROM `tabGL Entry`
			WHERE company = %s AND is_cancelled = 0
			GROUP BY account
			HAVING ABS(net_dr) > 0.001
		""", company, as_dict=True):
			erp_balances[r.account] = float(r.net_dr)

		# ── 3. Party lookup sets (customers + suppliers) ─────────────────────
		all_customers = set(frappe.get_all("Customer", pluck="name"))
		all_suppliers = set(frappe.get_all("Supplier", pluck="name"))

		debtors_acct   = encode_company_abbr(self.tally_debtors_account,   company)
		creditors_acct = encode_company_abbr(self.tally_creditors_account, company)

		# ERPNext case-insensitive name map
		erp_lower = {k.lower(): k for k in erp_balances}

		# ── 4. Walk Tally ledgers → build comparison rows ─────────────────────
		rows               = []
		party_tally_dr     = {debtors_acct: 0.0, creditors_acct: 0.0}
		matched_erp_names  = set()

		for tally_name, tally_bal in tally_ledgers.items():
			# Party ledger → aggregate into Debtors / Creditors
			if tally_name in all_customers:
				party_tally_dr[debtors_acct] = round(
					party_tally_dr[debtors_acct] + tally_bal, 2)
				continue
			if tally_name in all_suppliers:
				party_tally_dr[creditors_acct] = round(
					party_tally_dr[creditors_acct] + tally_bal, 2)
				continue
			# Skip the group-level Debtors/Creditors row (already aggregated above)
			if tally_name in (self.tally_debtors_account, self.tally_creditors_account):
				continue

			# Regular account → try to match in ERPNext
			erp_name   = encode_company_abbr(tally_name, company)
			erp_bal    = erp_balances.get(erp_name)
			match_type = "exact"

			if erp_bal is None:
				ci_match = erp_lower.get(erp_name.lower())
				if ci_match:
					erp_bal    = erp_balances[ci_match]
					erp_name   = ci_match
					match_type = "case"
				else:
					erp_name   = None
					erp_bal    = None
					match_type = "unmatched"

			if erp_name:
				matched_erp_names.add(erp_name)

			diff   = round(tally_bal - (erp_bal or 0.0), 2)
			status = self._reconcile_status(tally_bal, erp_bal, diff)

			rows.append({
				"tally_name":    tally_name,
				"tally_balance": tally_bal,
				"erp_account":   erp_name,
				"erp_balance":   erp_bal,
				"difference":    diff,
				"status":        status,
				"match_type":    match_type,
			})

		# ── 5. Party aggregate rows ───────────────────────────────────────────
		for acct, t_label in (
			(debtors_acct,   self.tally_debtors_account),
			(creditors_acct, self.tally_creditors_account),
		):
			tally_agg = party_tally_dr[acct]
			erp_bal   = erp_balances.get(acct, 0.0)
			diff      = round(tally_agg - erp_bal, 2)
			matched_erp_names.add(acct)
			rows.append({
				"tally_name":    t_label + " (all parties)",
				"tally_balance": tally_agg,
				"erp_account":   acct,
				"erp_balance":   erp_bal,
				"difference":    diff,
				"status":        self._reconcile_status(tally_agg, erp_bal, diff),
				"match_type":    "party_aggregate",
			})

		# ── 6. ERPNext accounts with no Tally counterpart ────────────────────
		for erp_acct, erp_bal in erp_balances.items():
			if erp_acct in matched_erp_names:
				continue
			if abs(erp_bal) < 0.01:
				continue
			# Skip party-side accounts (Debtors/Creditors already handled)
			acct_info = frappe.db.get_value(
				"Account", erp_acct, ["account_type", "is_group"], as_dict=True
			) or {}
			if acct_info.get("account_type") in ("Receivable", "Payable"):
				continue
			rows.append({
				"tally_name":    None,
				"tally_balance": None,
				"erp_account":   erp_acct,
				"erp_balance":   erp_bal,
				"difference":    None,
				"status":        "no_tally",
				"match_type":    "unmatched",
			})

		# ── 7. Sort: worst first ──────────────────────────────────────────────
		_order = {"diff": 0, "no_erp": 1, "no_tally": 2, "small_diff": 3, "matched": 4}
		rows.sort(key=lambda r: (
			_order.get(r["status"], 5),
			-abs(r.get("difference") or r.get("tally_balance") or r.get("erp_balance") or 0),
		))

		summary = {
			"total":      len(rows),
			"matched":    sum(1 for r in rows if r["status"] == "matched"),
			"small_diff": sum(1 for r in rows if r["status"] == "small_diff"),
			"diff":       sum(1 for r in rows if r["status"] == "diff"),
			"no_erp":     sum(1 for r in rows if r["status"] == "no_erp"),
			"no_tally":   sum(1 for r in rows if r["status"] == "no_tally"),
		}

		return {
			"rows":    rows,
			"summary": summary,
			"period":  {
				"from_date": str(period.from_date) if period.from_date else "",
				"to_date":   str(period.to_date)   if period.to_date   else "",
				"company":   company,
			},
		}

	def _parse_tally_trial_balance(self):
		"""
		Read the uploaded Trial Balance XML and return
		{ledger_name: signed_dr_balance}  — positive = Dr, negative = Cr.

		Handles multiple Tally export encodings (UTF-16, UTF-8-BOM, UTF-8).
		Handles CLOSINGBALANCE formats:
		  "45000.00 Dr"  →  +45000.00
		  "45000.00 Cr"  →  -45000.00
		  "-45000.00"    →  -45000.00  (older Tally: negative = Cr)
		"""
		import zipfile as _zf

		file_doc  = frappe.get_doc("File", {"file_url": self.tally_trial_balance})
		file_path = file_doc.get_full_path()

		# Read raw bytes → try encodings
		if _zf.is_zipfile(file_path):
			with _zf.ZipFile(file_path) as zf:
				raw = zf.read(zf.namelist()[0])
		else:
			with open(file_path, "rb") as fh:
				raw = fh.read()

		content = None
		for enc in ("utf-16", "utf-8-sig", "utf-8"):
			try:
				content = raw.decode(enc)
				break
			except (UnicodeDecodeError, UnicodeError):
				continue
		if content is None:
			frappe.throw(_("Could not decode the Trial Balance file. Use UTF-16 or UTF-8 export from TallyPrime."))

		soup = bs(content, "xml")
		result = {}

		for ledger in soup.find_all("LEDGER"):
			# NAME can be an attribute or a child tag
			name = ledger.get("NAME") or ""
			if not name and ledger.find("NAME"):
				name = ledger.find("NAME").get_text(strip=True)
			name = name.strip()
			if not name:
				continue

			cb = ledger.find("CLOSINGBALANCE")
			if not cb:
				continue
			bal = self._parse_tally_balance_str(cb.get_text(strip=True))
			if bal is not None and abs(bal) > 0.001:
				# Keep last occurrence (some XMLs repeat the same ledger)
				result[name] = round(bal, 2)

		return result

	@staticmethod
	def _parse_tally_balance_str(s):
		"""
		Parse a Tally CLOSINGBALANCE string to a signed float.
		Returns None on parse failure.
		"""
		if not s:
			return 0.0
		s = s.strip()
		is_cr = False
		if s.upper().endswith(" CR"):
			is_cr = True
			s = s[:-3].strip()
		elif s.upper().endswith(" DR"):
			s = s[:-3].strip()
		elif s.upper().endswith("CR"):
			is_cr = True
			s = s[:-2].strip()
		elif s.upper().endswith("DR"):
			s = s[:-2].strip()
		s = s.replace(",", "")
		try:
			val = float(s)
		except ValueError:
			return None
		# In Tally, Cr on an asset/income account means money owed/earned
		# Convention: positive = Dr, negative = Cr
		return -abs(val) if is_cr else val

	@staticmethod
	def _reconcile_status(tally_bal, erp_bal, diff):
		if erp_bal is None:
			return "no_erp"
		if abs(diff) < 0.01:
			return "matched"
		# Small diff: within 1 % of the larger of the two amounts
		scale = max(abs(tally_bal or 0), abs(erp_bal or 0), 1)
		if abs(diff) / scale < 0.01:
			return "small_diff"
		return "diff"

	def log(self, data=None):
		if isinstance(data, frappe.model.document.Document):
			if sys.exc_info()[1].__class__ != frappe.DuplicateEntryError:
				failed_import_log = json.loads(self.failed_import_log)
				doc = data.as_dict()
				exc_text = traceback.format_exc()
				failed_import_log.append({
					"doc": doc,
					"exc": exc_text,
					"category": _categorise_error(exc_text),  # structured triage field
				})
				self.failed_import_log = json.dumps(failed_import_log, separators=(",", ":"))
				self.save(ignore_version=True)
				frappe.db.commit() # nosemgrep

		else:
			data = data or self.status
			message = "\n".join(
				[
					"Data:",
					json.dumps(data, default=str, indent=4),
					"--" * 50,
					"\nException:",
					traceback.format_exc(),
				]
			)
			return frappe.log_error(title="Tally Migration Error", message=message)

	def set_status(self, status=""):
		self.status = status
		self.save()
