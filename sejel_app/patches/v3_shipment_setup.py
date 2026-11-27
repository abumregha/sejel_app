import frappe


def execute():
	"""Phase 1 setup for the unified Shipment module.

	DocType JSON creates the role and DocPerms during schema sync. This patch
	only covers things JSON cannot do: backfilling defaults on existing
	Marketing Company rows and guaranteeing the role exists if a site synced
	permissions before the role fixture was imported.
	"""
	if not frappe.db.exists("Role", "Sejel Company"):
		frappe.get_doc({
			"doctype": "Role",
			"role_name": "Sejel Company",
			"is_custom": 1,
			"module": "Sejel App",
			"type": "System Manager",
		}).insert(ignore_permissions=True, ignore_if_duplicate=True)

	for field, value in (
		("deposits_enabled", 0),
		("require_invoice_number", 0),
		("shortage_gap_tolerance_liters", 200),
		("pending_invoice_alert_days", 7),
	):
		frappe.db.sql(
			f"update `tabMarketing Company` set `{field}` = %s where `{field}` is null",
			(value,),
		)
