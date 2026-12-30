// Copyright (c) 2026, Greycube Technologies and contributors
// For license information, please see license.txt

frappe.provide("erpnext.tally_migration");

frappe.ui.form.on("GC Tally Migration", {
    onload: function (frm) {
        let reload_status = true;
        frappe.realtime.on("tally_migration_progress_update", function (data) {
            if (reload_status) {
                frappe.model.with_doc(frm.doc.doctype, frm.doc.name, () => {
                    frm.refresh_header();
                });
                reload_status = false;
            }
            frm.dashboard.show_progress(data.title, (data.count / data.total) * 100, data.message);
            let error_occurred = data.count === -1;
            if (data.count == data.total || error_occurred) {
                window.setTimeout(
                    (title) => {
                        frm.dashboard.hide_progress(title);
                        frm.reload_doc();
                        if (error_occurred) {
                            frappe.msgprint({
                                message: __("An error has occurred during {0}. Check {1} for more details", [
                                    repl(
                                        "<a href='/app/tally-migration/%(tally_document)s' class='variant-click'>%(tally_document)s</a>",
                                        {
                                            tally_document: frm.docname,
                                        }
                                    ),
                                    "<a href='/app/error-log' class='variant-click'>Error Log</a>",
                                ]),
                                title: __("GC Tally Migration Error"),
                                indicator: "red",
                            });
                        }
                    },
                    2000,
                    data.title
                );
            }
        });
    },

    refresh: function (frm) {
        frm.trigger("show_logs_preview");
        frm.trigger("setup_reconcile_button");
        erpnext.tally_migration.failed_import_log = JSON.parse(frm.doc.failed_import_log);
        erpnext.tally_migration.fixed_errors_log = JSON.parse(frm.doc.fixed_errors_log);

        ["default_round_off_account", "default_warehouse", "default_cost_center"].forEach((account) => {
            frm.toggle_reqd(account, frm.doc.is_master_data_imported === 1);
            frm.toggle_enable(account, frm.doc.is_day_book_data_processed != 1);
        });

        if (frm.doc.master_data && !frm.doc.is_master_data_imported) {
            if (frm.doc.is_master_data_processed) {
                if (frm.doc.status != "Importing Master Data") {
                    frm.events.add_button(frm, __("Import Master Data"), "import_master_data");
                }
            } else {
                if (frm.doc.status != "Processing Master Data") {
                    frm.events.add_button(frm, __("Process Master Data"), "process_master_data");
                }
            }
        }

        if (frm.doc.day_book_data && !frm.doc.is_day_book_data_imported) {
            if (frm.doc.is_day_book_data_processed) {
                // Run Patches button — always show before import so users run validation first
                if (frm.doc.status != "Importing Day Book Data") {
                    frm.add_custom_button(__("Run Patches & Validate"), () => {
                        frm.disable_save();
                        frm.page.set_indicator(__("Running patches…"), "orange");
                        frappe.call({
                            doc: frm.doc,
                            method: "run_pre_import_patches",
                            freeze: true,
                            freeze_message: __("Analysing vouchers and applying patches…"),
                            callback(r) {
                                frm.enable_save();
                                frm.page.clear_indicator();
                                if (r.message) {
                                    frm.events.show_patch_report(frm, r.message);
                                }
                            },
                        });
                    }, __("Patches"));

                    frm.events.add_button(frm, __("Import Day Book Data"), "import_day_book_data");
                }
            } else {
                if (frm.doc.status != "Processing Day Book Data") {
                    frm.events.add_button(frm, __("Process Day Book Data"), "process_day_book_data");
                }
            }
        }
    },

    erpnext_company: function (frm) {
        frappe.db.exists("Company", frm.doc.erpnext_company).then((exists) => {
            if (exists) {
                frappe.msgprint(
                    __(
                        "Company {0} already exists. Continuing will overwrite the Company and Chart of Accounts",
                        [frm.doc.erpnext_company]
                    )
                );
            }
        });
    },

    add_button: function (frm, label, method) {
        frm.add_custom_button(label, () => {
            // Disable button immediately to prevent double-click creating two RQ jobs.
            // frm.reload_doc() must NOT be called here — it fires before the worker sets
            // the status flag, so the button reappears and the second click enqueues a
            // second job whose doc.modified races with the first, causing a
            // "Document has been modified" error on Job 1.
            // The realtime tally_migration_progress_update handler already reloads on finish.
            frm.disable_save();
            frm.page.set_indicator(__("Processing..."), "orange");
            frm.call({
                doc: frm.doc,
                method: method,
                freeze: true,
            });
        });
    },

    render_html_table(frm, shown_logs, hidden_logs, field) {
        if (shown_logs && shown_logs.length > 0) {
            frm.toggle_display(field, true);
        } else {
            frm.toggle_display(field, false);
            return;
        }
        let rows = erpnext.tally_migration.get_html_rows(frm, shown_logs, field);
        let rows_head, table_caption;

        let table_footer =
            hidden_logs && hidden_logs.length > 0
                ? `<tr class="text-muted">
				<td colspan="4">And ${hidden_logs.length} more others</td>
			</tr>`
                : "";

        if (field === "fixed_error_log_preview") {
            rows_head = `<th width="75%">${__("Meta Data")}</th>
			<th width="10%">${__("Unresolve")}</th>`;
            table_caption = "Resolved Issues";
        } else {
            rows_head = `<th width="75%">${__("Error Message")}</th>
			<th width="10%">${__("Create")}</th>`;
            table_caption = "Error Log";
        }

        frm.get_field(field).$wrapper.html(`
			<table class="table table-bordered">
				<caption>${table_caption}</caption>
				<tr class="text-muted">
					<th width="5%">${__("#")}</th>
					<th width="10%">${__("DocType")}</th>
					${rows_head}
				</tr>
				${rows}
				${table_footer}
			</table>
		`);
    },

    show_error_summary(frm) {
        let summary = erpnext.tally_migration.failed_import_log.reduce((summary, row) => {
            if (row.doc) {
                if (summary[row.doc.doctype]) {
                    summary[row.doc.doctype] += 1;
                } else {
                    summary[row.doc.doctype] = 1;
                }
            }
            return summary;
        }, {});
        console.table(summary);
    },

    show_logs_preview(frm) {
        let empty = "[]";
        let import_log = frm.doc.failed_import_log || empty;
        let completed_log = frm.doc.fixed_errors_log || empty;
        let render_section = !(import_log === completed_log && import_log === empty);

        frm.toggle_display("import_log_section", render_section);
        if (render_section) {
            frm.trigger("show_error_summary");
            frm.trigger("show_errored_import_log");
            frm.trigger("show_fixed_errors_log");
        }
    },

    // ── Reconciliation ───────────────────────────────────────────────────────

    setup_reconcile_button(frm) {
        /* Show "Reconcile" button whenever daybook is imported. */
        if (!frm.doc.is_day_book_data_imported) return;

        frm.add_custom_button(__("Reconcile"), () => {
            if (!frm.doc.tally_trial_balance) {
                frappe.msgprint({
                    title: __("No Trial Balance File"),
                    message: __("Upload a Tally Trial Balance XML first. "
                        + "In TallyPrime: Gateway of Tally → Display More Reports → "
                        + "Trial Balance → Export → XML (UTF-16)."),
                    indicator: "orange",
                });
                return;
            }
            frm.disable_save();
            frm.page.set_indicator(__("Reconciling…"), "orange");
            frappe.call({
                doc: frm.doc,
                method: "run_reconciliation",
                freeze: true,
                freeze_message: __("Comparing Tally and ERPNext balances…"),
                callback(r) {
                    frm.enable_save();
                    frm.page.clear_indicator();
                    if (r.message) {
                        frm.events.render_reconciliation(frm, r.message);
                    }
                },
            });
        }, __("Reconciliation"));
    },

    render_reconciliation(frm, result) {
        const { rows, summary, period } = result;

        // ── Helpers ──────────────────────────────────────────────────────────
        const badge = (status) => {
            const map = {
                matched:    ["green",  "✅ Matched"],
                small_diff: ["yellow", "⚠ Small diff"],
                diff:       ["red",    "❌ Difference"],
                no_erp:     ["orange", "? Not in ERP"],
                no_tally:   ["blue",   "ℹ Not in Tally"],
            };
            const [color, label] = map[status] || ["gray", status];
            return `<span class="indicator-pill ${color}" style="font-size:11px">${label}</span>`;
        };

        const fmt = (val) => {
            if (val === null || val === undefined) return "—";
            const n = parseFloat(val);
            const sign  = n < 0 ? "Cr " : "Dr ";
            const color = n < 0 ? "var(--red-500)" : "var(--green-600)";
            return `<span style="color:${color};font-variant-numeric:tabular-nums">
                ${sign}${Math.abs(n).toLocaleString("en-IN",
                    {minimumFractionDigits:2, maximumFractionDigits:2})}
            </span>`;
        };

        const fmtDiff = (val) => {
            if (val === null || val === undefined) return "—";
            const n = parseFloat(val);
            if (Math.abs(n) < 0.01)
                return `<span style="color:var(--green-600)">0.00</span>`;
            const color = Math.abs(n) > 1000 ? "var(--red-500)" : "var(--yellow-500)";
            return `<span style="color:${color};font-weight:600">
                ${n > 0 ? "+" : ""}${n.toLocaleString("en-IN",
                    {minimumFractionDigits:2, maximumFractionDigits:2})}
            </span>`;
        };

        // ── Summary cards ─────────────────────────────────────────────────────
        const summaryHtml = `
        <div style="display:flex;gap:12px;flex-wrap:wrap;margin-bottom:16px">
            ${[
                ["Matched",      summary.matched,    "green"],
                ["Small Diff",   summary.small_diff, "yellow"],
                ["Difference",   summary.diff,       "red"],
                ["Not in ERP",   summary.no_erp,     "orange"],
                ["Not in Tally", summary.no_tally,   "blue"],
            ].map(([label, count, color]) => `
            <div style="background:var(--bg-color);border:1px solid var(--border-color);
                        border-radius:6px;padding:10px 18px;text-align:center;min-width:100px">
                <div style="font-size:22px;font-weight:700;color:var(--${color}-500)">${count}</div>
                <div style="font-size:11px;color:var(--text-muted)">${label}</div>
            </div>`).join("")}
        </div>
        <div style="font-size:11px;color:var(--text-muted);margin-bottom:12px">
            ERPNext GL period: <b>${period.from_date}</b> → <b>${period.to_date}</b>
            &nbsp;|&nbsp; Company: <b>${period.company}</b>
        </div>`;

        // ── Filter toolbar ────────────────────────────────────────────────────
        const filterBarHtml = `
        <div style="display:flex;gap:8px;margin-bottom:12px;flex-wrap:wrap;align-items:center">
            <button class="btn btn-xs btn-default recon-filter active" data-filter="all">
                All (${summary.total})</button>
            <button class="btn btn-xs btn-danger recon-filter" data-filter="diff">
                Differences (${summary.diff})</button>
            <button class="btn btn-xs btn-warning recon-filter" data-filter="no_erp">
                Not in ERP (${summary.no_erp})</button>
            <button class="btn btn-xs btn-info recon-filter" data-filter="no_tally">
                Not in Tally (${summary.no_tally})</button>
            <button class="btn btn-xs btn-success recon-filter" data-filter="matched">
                Matched (${summary.matched})</button>
            <button class="btn btn-xs btn-default" id="recon-export-csv" style="margin-left:auto">
                ⬇ Export CSV</button>
        </div>`;

        // ── Table rows ────────────────────────────────────────────────────────
        const tableRows = rows.map(r => {
            const erpLink = r.erp_account
                ? `<a href="/app/general-ledger?account=${encodeURIComponent(r.erp_account)}&company=${encodeURIComponent(period.company)}"
                      target="_blank" style="font-size:12px">${r.erp_account}</a>`
                : `<span style="color:var(--text-muted)">—</span>`;
            return `<tr data-status="${r.status}">
                <td style="font-size:12px">${r.tally_name ||
                    '<span style="color:var(--text-muted)">—</span>'}</td>
                <td style="text-align:right">${fmt(r.tally_balance)}</td>
                <td>${erpLink}</td>
                <td style="text-align:right">${fmt(r.erp_balance)}</td>
                <td style="text-align:right">${fmtDiff(r.difference)}</td>
                <td>${badge(r.status)}</td>
            </tr>`;
        }).join("");

        const tableHtml = `
        <table class="table table-bordered table-condensed" id="recon-table"
               style="font-size:12px;margin-bottom:0">
            <thead style="background:var(--subtle-fg)">
                <tr>
                    <th style="width:26%">Tally Account</th>
                    <th style="width:13%;text-align:right">Tally Balance</th>
                    <th style="width:26%">ERPNext Account</th>
                    <th style="width:13%;text-align:right">ERP Balance</th>
                    <th style="width:11%;text-align:right">Difference</th>
                    <th style="width:11%">Status</th>
                </tr>
            </thead>
            <tbody>${tableRows}</tbody>
        </table>`;

        // ── Render into the HTML field ────────────────────────────────────────
        const wrapper = frm.get_field("reconciliation_preview").$wrapper;
        wrapper.html(`
        <div style="padding:8px 0">
            ${summaryHtml}
            ${filterBarHtml}
            <div style="overflow-x:auto;max-height:600px;overflow-y:auto;
                        border:1px solid var(--border-color);border-radius:4px">
                ${tableHtml}
            </div>
        </div>`);

        // ── Filter button click handlers ──────────────────────────────────────
        wrapper.find(".recon-filter").on("click", function() {
            wrapper.find(".recon-filter").removeClass("active");
            $(this).addClass("active");
            const filter = $(this).data("filter");
            wrapper.find("#recon-table tbody tr").each(function() {
                const status = $(this).data("status");
                $(this).toggle(filter === "all" || status === filter);
            });
        });

        // ── CSV export ────────────────────────────────────────────────────────
        wrapper.find("#recon-export-csv").on("click", () => {
            const csvRows = [
                ["Tally Account","Tally Balance","ERP Account","ERP Balance","Difference","Status"],
                ...rows.map(r => [
                    r.tally_name || "",
                    r.tally_balance ?? "",
                    r.erp_account  || "",
                    r.erp_balance  ?? "",
                    r.difference   ?? "",
                    r.status,
                ])
            ];
            const csv  = csvRows
                .map(row => row.map(v => `"${String(v).replace(/"/g,'""')}"`).join(","))
                .join("\n");
            const blob = new Blob([csv], { type: "text/csv" });
            const url  = URL.createObjectURL(blob);
            const a    = document.createElement("a");
            a.href = url; a.download =
                `tally_reconciliation_${frappe.datetime.get_today()}.csv`;
            a.click(); URL.revokeObjectURL(url);
        });

        // Scroll to result
        frm.get_field("reconciliation_preview").$wrapper[0]
            .scrollIntoView({ behavior: "smooth" });
    },

    show_patch_report(frm, report) {
        /* Render the pre-import patch report as a modal dialog. */
        const { patched, settings_fixed, blocking, warnings } = report;

        let html = `<div style="font-family:var(--font-stack);font-size:13px;line-height:1.6">`;

        // ── Patches applied ──────────────────────────────────────────────────
        html += `<h5 style="margin-top:0;color:var(--text-color)">✅ Patches Applied</h5>`;
        if (patched.vouchers_modified > 0) {
            html += `<p style="margin:4px 0 8px">
                <b>${patched.vouchers_modified}</b> voucher(s) modified,
                <b>${patched.lines_modified}</b> line(s) patched in the JSON file.
            </p>`;
        } else {
            html += `<p style="margin:4px 0 8px;color:var(--text-muted)">No patches needed — JSON was already clean.</p>`;
        }

        // ── Settings fixed ───────────────────────────────────────────────────
        if (settings_fixed && settings_fixed.length) {
            html += `<h5 style="color:var(--text-color)">⚙️ Settings Fixed</h5><ul style="margin:0 0 8px;padding-left:18px">`;
            settings_fixed.forEach(s => { html += `<li>${frappe.utils.escape_html(s)}</li>`; });
            html += `</ul>`;
        }

        // ── Blocking issues ──────────────────────────────────────────────────
        if (blocking && blocking.length) {
            html += `<h5 style="color:var(--red-500)">🚫 Must Fix Before Import (${blocking.length})</h5>
                <ul style="margin:0 0 8px;padding-left:18px;color:var(--red-500)">`;
            blocking.forEach(b => { html += `<li>${frappe.utils.escape_html(b)}</li>`; });
            html += `</ul><p style="color:var(--red-500);font-weight:600">
                Fix all blocking issues, then click <em>Run Patches &amp; Validate</em> again
                before clicking <em>Import Day Book Data</em>.
            </p>`;
        } else {
            html += `<p style="margin:4px 0 8px;color:var(--green-500);font-weight:600">
                ✅ No blocking issues — safe to click <em>Import Day Book Data</em>.
            </p>`;
        }

        // ── Warnings ─────────────────────────────────────────────────────────
        if (warnings && warnings.length) {
            html += `<h5 style="color:var(--yellow-500)">⚠️ Warnings (${warnings.length})</h5>
                <ul style="margin:0 0 8px;padding-left:18px;color:var(--yellow-500)">`;
            warnings.forEach(w => { html += `<li>${frappe.utils.escape_html(w)}</li>`; });
            html += `</ul>`;
        }

        html += `</div>`;

        const indicator = blocking && blocking.length ? "red" : "green";
        const title     = blocking && blocking.length
            ? __("Patches Applied — Blocking Issues Found")
            : __("Patches Applied — Ready to Import");

        frappe.msgprint({ title, message: html, indicator, wide: true });
    },

    show_errored_import_log(frm) {
        let import_log = erpnext.tally_migration.failed_import_log;
        // Show all entries — original code only showed first 20 with no expand
        let logs = import_log;
        let hidden_logs = [];

        frm.events.render_html_table(frm, logs, hidden_logs, "failed_import_preview");
    },

    show_fixed_errors_log(frm) {
        let completed_log = erpnext.tally_migration.fixed_errors_log;
        let logs = completed_log.slice(0, 20);
        let hidden_logs = completed_log.slice(20);

        frm.events.render_html_table(frm, logs, hidden_logs, "fixed_error_log_preview");
    },
});

erpnext.tally_migration.getError = (traceback) => {
    /* Extracts the Error Message from the Python Traceback or Solved error */
    let is_multiline = traceback.trim().indexOf("\n") != -1;
    let message;

    if (is_multiline) {
        let exc_error_idx = traceback.trim().lastIndexOf("\n") + 1;
        let error_line = traceback.substr(exc_error_idx);
        let split_str_idx = error_line.indexOf(":") > 0 ? error_line.indexOf(":") + 1 : 0;
        message = error_line.slice(split_str_idx).trim();
    } else {
        message = traceback;
    }

    return message;
};

erpnext.tally_migration.cleanDoc = (obj) => {
    /* Strips all null and empty values of your JSON object */
    let temp = obj;
    $.each(temp, function (key, value) {
        if (value === "" || value === null) {
            delete obj[key];
        } else if (Object.prototype.toString.call(value) === "[object Object]") {
            erpnext.tally_migration.cleanDoc(value);
        } else if ($.isArray(value)) {
            $.each(value, function (k, v) {
                erpnext.tally_migration.cleanDoc(v);
            });
        }
    });
    return temp;
};

erpnext.tally_migration.unresolve = (frm, document) => {
    /* Mark document migration as unresolved ie. move to failed error log */
    let failed_log = erpnext.tally_migration.failed_import_log;
    let fixed_log = erpnext.tally_migration.fixed_errors_log;

    let modified_fixed_log = fixed_log.filter((row) => {
        if (!frappe.utils.deep_equal(erpnext.tally_migration.cleanDoc(row.doc), document)) {
            return row;
        }
    });

    failed_log.push({ doc: document, exc: `Marked unresolved on ${Date()}` });

    frm.doc.failed_import_log = JSON.stringify(failed_log);
    frm.doc.fixed_errors_log = JSON.stringify(modified_fixed_log);

    frm.dirty();
    frm.save();
};

erpnext.tally_migration.resolve = (frm, document) => {
    /* Mark document migration as resolved ie. move to fixed error log */
    let failed_log = erpnext.tally_migration.failed_import_log;
    let fixed_log = erpnext.tally_migration.fixed_errors_log;

    let modified_failed_log = failed_log.filter((row) => {
        if (!frappe.utils.deep_equal(erpnext.tally_migration.cleanDoc(row.doc), document)) {
            return row;
        }
    });
    fixed_log.push({ doc: document, exc: `Solved on ${Date()}` });

    frm.doc.failed_import_log = JSON.stringify(modified_failed_log);
    frm.doc.fixed_errors_log = JSON.stringify(fixed_log);

    frm.dirty();
    frm.save();
};

erpnext.tally_migration.create_new_doc = (frm, document) => {
    /* Mark as resolved and create new document */
    erpnext.tally_migration.resolve(frm, document);
    return frappe.call({
        type: "POST",
        method: "tally_migration.tally_migration.doctype.tally_migration.tally_migration.new_doc",
        args: {
            document,
        },
        freeze: true,
        callback: function (r) {
            if (!r.exc) {
                frappe.model.sync(r.message);
                frappe.get_doc(r.message.doctype, r.message.name).__run_link_triggers = true;
                frappe.set_route("Form", r.message.doctype, r.message.name);
            }
        },
    });
};

erpnext.tally_migration.get_html_rows = (frm, logs, field) => {
    let index = 0;
    let rows = logs
        .map(({ doc, exc }) => {
            let id = frappe.dom.get_unique_id();
            let traceback = exc;

            let error_message = erpnext.tally_migration.getError(traceback);
            index++;

            let show_traceback = `
				<button class="btn btn-default btn-xs m-3" type="button" data-toggle="collapse" data-target="#${id}-traceback" aria-expanded="false" aria-controls="${id}-traceback">
					${__("Show Traceback")}
				</button>
				<div class="collapse margin-top" id="${id}-traceback">
					<div class="well">
						<pre style="font-size: smaller;">${traceback}</pre>
					</div>
				</div>`;

            let show_doc = `
				<button class='btn btn-default btn-xs m-3' type='button' data-toggle='collapse' data-target='#${id}-doc' aria-expanded='false' aria-controls='${id}-doc'>
					${__("Show Document")}
				</button>
				<div class="collapse margin-top" id="${id}-doc">
					<div class="well">
						<pre style="font-size: smaller;">${JSON.stringify(erpnext.tally_migration.cleanDoc(doc), null, 1)}</pre>
					</div>
				</div>`;

            let create_button = `
				<button class='btn btn-default btn-xs m-3' type='button' onclick='erpnext.tally_migration.create_new_doc(${JSON.stringify(
                doc
            )})'>
					${__("Create Document")}
				</button>`;

            let mark_as_unresolved = `
				<button class='btn btn-default btn-xs m-3' type='button' onclick='erpnext.tally_migration.unresolve(${JSON.stringify(
                doc
            )})'>
					${__("Mark as unresolved")}
				</button>`;

            if (field === "fixed_error_log_preview") {
                return `<tr>
							<td>${index}</td>
							<td>
								<div>${doc.doctype}</div>
							</td>
							<td>
								<div>${error_message}</div>
								<div>${show_doc}</div>
							</td>
							<td>
								<div>${mark_as_unresolved}</div>
							</td>
						</tr>`;
            } else {
                return `<tr>
							<td>${index}</td>
							<td>
								<div>${doc.doctype}</div>
							</td>
							<td>
								<div>${error_message}</div>
								<div>${show_traceback}</div>
								<div>${show_doc}</div>
							</td>
							<td>
								<div>${create_button}</div>
							</td>
						</tr>`;
            }
        })
        .join("");

    return rows;
};

