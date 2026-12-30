"""Shipment API: scoped CRUD wrappers and three explicit-permission reports.

Every endpoint here does its own role check AND station check. The generic
CRUD in views.py delegates Shipment create/update/detail to this module so
company-only fields and anomaly confirmation are enforced on every write path.
"""

import html
import io
import json

import frappe
from frappe import _
from frappe.utils import add_days, cint, get_last_day, getdate, random_string, today

from ..sejel_app.doctype.shipment.shipment import (
	COMPANY_ONLY_FIELDS,
	detect_anomalies,
	get_company_settings,
	get_deposit_balance,
	get_station_deposit_balance,
)
from .scoping import check_station, check_station_payload, scoped_station

SHIPMENT_ROLES = [
	"System Manager", "Sejel Company", "Sejel Manager", "Sejel Finance", "Sejel Supervisor",
]
COMPANY_ROLES = ["System Manager", "Sejel Company"]

# Station report is deliberately free of measured/shortage and money columns.
STATION_FIELDS = (
	"name", "station", "invoice_number", "manual_invoice_number", "sales_invoice_number",
	"shipment_date", "invoiced_qty", "status", "invoice_status",
)
STATUS_LABELS = {
	"scheduled": "مجدولة",
	"in_transit": "في الطريق",
	"received": "مستلمة",
	"undelivered": "غير مسلّمة",
}

COMPANY_FIELDS = STATION_FIELDS + (
	"fuel_type", "measured_qty", "stated_shortage", "measured_shortage", "shortage_gap",
	"received_unmeasured",
)


def _parse_rows(rows):
	"""Parse the bulk batch (JSON string, list, or {rows: [...]})."""
	if isinstance(rows, str):
		try:
			rows = json.loads(rows)
		except ValueError:
			frappe.throw(_("بيانات الطلب غير صالحة"), frappe.ValidationError)
	if isinstance(rows, dict):
		rows = rows.get("rows")
	return rows


def _parse(data):
	if isinstance(data, str):
		try:
			data = json.loads(data)
		except ValueError:
			frappe.throw(_("بيانات الطلب غير صالحة"), frappe.ValidationError)
	return dict(data or {})


def _require_roles(allowed):
	"""Role gate that also works under FrappeTestCase.

	`frappe.only_for` deliberately no-ops when `frappe.flags.in_test` is set,
	which would make automated cross-role probes meaningless.
	"""
	if frappe.session.user == "Administrator":
		return
	if set(frappe.get_roles()).isdisjoint(allowed):
		frappe.throw(_("ليست لديك صلاحية للوصول إلى بيانات الشحنات هذه"), frappe.PermissionError)


def _has_company_access():
	roles = frappe.get_roles()
	return "System Manager" in roles or "Sejel Company" in roles


class ShipmentAnomalyRequired(frappe.ValidationError):
	"""Raised when a quantity anomaly needs explicit confirmation.

	A distinct type so a bulk call can tell "needs confirmation" apart from a
	real validation failure and report it per row.
	"""


def _insert_shipment(data, station):
	"""(Re)insert one Shipment row. Returns (name, duplicate). Shared by the
	single-shot create and the bulk create so both enforce identical rules.
	"""
	request_id = data.pop("request_id", None) or None
	confirm_anomaly = cint(data.pop("confirm_anomaly", 0))
	confirm_unmeasured = cint(data.pop("confirm_unmeasured", 0))
	for key in ("name", "owner", "doctype", "idx", "creation", "modified", "modified_by"):
		data.pop(key, None)
	data["station"] = station
	if not _has_company_access():
		for field in COMPANY_ONLY_FIELDS:
			data.pop(field, None)

	if request_id:
		existing = frappe.db.get_value(
			"Shipment", {"request_id": request_id, "owner": frappe.session.user}, "name"
		)
		if existing:
			return existing, True
		data["request_id"] = request_id  # persisted so a retry is idempotent

	doc = frappe.get_doc({"doctype": "Shipment", **data})
	warnings = detect_anomalies(doc)
	if warnings and not confirm_anomaly:
		raise ShipmentAnomalyRequired(
			_("تنبيه في الكمية — {0}").format(" ".join(w.get("message", "") for w in warnings))
		)
	doc.flags.confirm_anomaly = confirm_anomaly
	doc.flags.confirm_unmeasured = confirm_unmeasured
	doc.insert()
	return doc.name, False


def _serialize(doc):
	"""Company-only fields are removed from EVERY non-company response."""
	if not _has_company_access():
		doc.apply_fieldlevel_read_permissions()
	out = doc.as_dict()
	if not _has_company_access():
		for field in COMPANY_ONLY_FIELDS:
			out.pop(field, None)
	return out


def _validate_period(month, year):
	month, year = cint(month), cint(year)
	if not month or not year or month < 1 or month > 12 or year < 2000:
		frappe.throw(_("السنة والشهر مطلوبان"), frappe.ValidationError)
	return month, year


def _resolve_station(station):
	"""Explicit station wins, a bound user is confined to their own station."""
	bound = scoped_station()
	if isinstance(bound, list):
		if not bound:
			frappe.throw(_("غير مصرح لك بالوصول إلى بيانات المحطات"), frappe.PermissionError)
		if station and station not in bound:
			frappe.throw(_("غير مصرح لك بالوصول إلا لبيانات شركتك"), frappe.PermissionError)
		if station:
			return station
		if len(bound) == 1:
			return bound[0]
		frappe.throw(_("المحطة مطلوبة"), frappe.ValidationError)
	if bound:
		if station and station != bound:
			frappe.throw(_("غير مصرح لك بالوصول إلا لبيانات محطتك"), frappe.PermissionError)
		return bound
	if station:
		if not frappe.db.exists("Station", station):
			frappe.throw(_("المحطة غير موجودة"))
		return station
	frappe.throw(_("المحطة مطلوبة"), frappe.ValidationError)


def _rows(station, year, month, fields):
	start = f"{year:04d}-{month:02d}-01"
	end = get_last_day(start)
	columns = ", ".join(f"`{field}`" for field in fields)
	return frappe.db.sql(
		f"""select {columns} from `tabShipment`
		where station = %s and shipment_date between %s and %s
		order by shipment_date, name""",
		(station, start, end),
		as_dict=True,
	)


def _totals(rows):
	return {
		"count": len(rows),
		"total_invoiced_qty": sum(float(r.invoiced_qty or 0) for r in rows),
	}


# ---- SPA capability probe (auth.py is intentionally untouched) -------------

# ---- write paths (called by views.crud_list / views.crud_detail) ------------

@frappe.whitelist()
def check_anomaly_warnings(payload=None):
	"""Preflight check. Returns structured warnings for the SPA confirm dialog."""
	_require_roles(SHIPMENT_ROLES)
	data = _parse(payload)
	check_station_payload("Shipment", data)
	for key in ("name", "owner", "request_id", "confirm_anomaly", "confirm_unmeasured"):
		data.pop(key, None)
	doc = frappe.get_doc({"doctype": "Shipment", **data})
	warnings = detect_anomalies(doc)
	return {"warnings": warnings, "requires_confirmation": bool(warnings)}


@frappe.whitelist()
def create(data=None):
	_require_roles(SHIPMENT_ROLES)
	data = _parse(data)
	check_station_payload("Shipment", data)

	station = data.get("station")
	request_id = data.pop("request_id", None) or None
	confirm_anomaly = cint(data.pop("confirm_anomaly", 0))
	confirm_unmeasured = cint(data.pop("confirm_unmeasured", 0))
	data.pop("name", None)
	data.pop("owner", None)

	if request_id:
		existing = frappe.db.get_value(
			"Shipment", {"request_id": request_id, "owner": frappe.session.user}, "name"
		)
		if existing:
			return _serialize(frappe.get_doc("Shipment", existing))

	data["request_id"] = request_id
	data["confirm_anomaly"] = confirm_anomaly
	data["confirm_unmeasured"] = confirm_unmeasured
	name, _duplicate = _insert_shipment(data, station)
	return _serialize(frappe.get_doc("Shipment", name))


# Many shipments arrive on the same day (one per invoice/truck). The client
# needs to record them in one pass; this endpoint reuses the single-shipment
# rules per row and reports a result per row, so one bad row cannot lose the
# others. Each row is isolated in its own savepoint.
MAX_BULK_ROWS = 50


@frappe.whitelist()
def create_many(station=None, rows=None, confirm_anomaly=0):
	"""Create several shipments for one station in a single call.

	Returns {station, created: [{row, name, duplicate}], errors: [{row, message,
	anomaly}], requires_confirmation}. Rows are all-or-nothing *per row*.
	"""
	_require_roles(SHIPMENT_ROLES)
	station = _resolve_station(station)
	check_station_payload("Shipment", {"station": station})

	rows = _parse_rows(rows)
	if not isinstance(rows, list) or not rows:
		frappe.throw(_("لا توجد شحنات للحفظ"), frappe.ValidationError)
	if len(rows) > MAX_BULK_ROWS:
		frappe.throw(
			_("الحد الأقصى {0} شحنة في المرة الواحدة").format(MAX_BULK_ROWS),
			frappe.ValidationError,
		)
	confirm_all = cint(confirm_anomaly)

	created, errors = [], []
	for index, raw in enumerate(rows, start=1):
		row = _parse(raw)
		row_station = row.pop("station", None)
		if row_station and row_station != station:
			errors.append({
				"row": index, "anomaly": False,
				"message": _("كل الشحنات في الطلب يجب أن تكون لنفس المحطة"),
			})
			continue
		if not confirm_all:
			row.pop("confirm_anomaly", None)
		else:
			row["confirm_anomaly"] = 1

		save_point = "bulk_shipment_" + random_string(8)
		frappe.db.savepoint(save_point)
		try:
			name, duplicate = _insert_shipment(row, station)
		except Exception as exc:
			frappe.db.rollback(save_point=save_point)
			errors.append({
				"row": index,
				"anomaly": isinstance(exc, ShipmentAnomalyRequired),
				"message": str(exc) or _("تعذر حفظ الشحنة"),
			})
		else:
			created.append({"row": index, "name": name, "duplicate": duplicate})

	return {
		"station": station,
		"created": created,
		"errors": errors,
		"requires_confirmation": bool(errors) and all(e["anomaly"] for e in errors),
	}


@frappe.whitelist()
def update(name, data=None):
	check_station("Shipment", name)
	_require_roles(SHIPMENT_ROLES)
	data = _parse(data)
	check_station_payload("Shipment", data)

	confirm_anomaly = cint(data.pop("confirm_anomaly", 0))
	confirm_unmeasured = cint(data.pop("confirm_unmeasured", 0))
	for key in ("name", "owner", "doctype", "request_id"):
		data.pop(key, None)

	doc = frappe.get_doc("Shipment", name)
	doc.update(data)
	warnings = detect_anomalies(doc)
	if warnings and not confirm_anomaly:
		frappe.throw(
			_("هذه الشحنة تحتوي على إنذار في الكمية — يرجى التأكيد قبل الحفظ"),
			frappe.ValidationError,
		)
	doc.flags.confirm_anomaly = confirm_anomaly
	doc.flags.confirm_unmeasured = confirm_unmeasured
	doc.save()
	return _serialize(doc)


@frappe.whitelist()
def get_detail(name):
	check_station("Shipment", name)
	frappe.has_permission("Shipment", "read", doc=name, throw=True)
	return _serialize(frappe.get_doc("Shipment", name))


# ---- report 1: station-facing, no money / measurement / shortage -----------

@frappe.whitelist()
def shipments_monthly_station(month=None, year=None, station=None):
	_require_roles(SHIPMENT_ROLES)
	month, year = _validate_period(month, year)
	station = _resolve_station(station)
	rows = _rows(station, year, month, STATION_FIELDS)
	return {
		"rows": rows,
		"totals": _totals(rows),
		"station": station,
		"station_name": frappe.db.get_value("Station", station, "station_name") or station,
		"month": month,
		"year": year,
	}


@frappe.whitelist()
def shipments_monthly_station_export(month=None, year=None, station=None):
	"""Excel export of report 1 — intentionally carries no financial columns."""
	report = shipments_monthly_station(month=month, year=year, station=station)
	import io as _io
	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Font
	from werkzeug.wrappers import Response

	wb = Workbook()
	ws = wb.active
	ws.title = "الشحنات"
	ws.append(["رقم الفاتورة", "التاريخ", "كمية الفاتورة (لتر)", "الحالة", "حالة الفاتورة"])
	for cell in ws[1]:
		cell.font = Font(bold=True)
		cell.alignment = Alignment(horizontal="center")
	for row in report["rows"]:
		ws.append([
			row.invoice_number or row.manual_invoice_number or "",
			str(row.shipment_date or ""),
			float(row.invoiced_qty or 0),
			STATUS_LABELS.get(row.status, row.status or ""),
			row.invoice_status,
		])
	ws.append(["الإجمالي", "", report["totals"]["total_invoiced_qty"], "", ""])
	buf = _io.BytesIO()
	wb.save(buf)
	resp = Response(
		buf.getvalue(),
		mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
	)
	resp.headers["Content-Disposition"] = (
		f'attachment; filename="shipments-{report["year"]}-{report["month"]:02d}.xlsx"'
	)
	return resp


@frappe.whitelist()
def shipments_monthly_station_print(month=None, year=None, station=None):
	"""Print-ready RTL A4 HTML for report 1. No financial data is rendered."""
	report = shipments_monthly_station(month=month, year=year, station=station)
	body = "".join(
		"<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
			html.escape(str(r.invoice_number or r.manual_invoice_number or "")),
			html.escape(str(r.shipment_date or "")),
			html.escape(f"{float(r.invoiced_qty or 0):,.2f}"),
			html.escape(STATUS_LABELS.get(r.status, str(r.status or ""))),
		)
		for r in report["rows"]
	)
	return f"""<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<title>تقرير الشحنات</title>
<style>
@page {{ size: A4; margin: 14mm; }}
body {{ font-family: Tahoma, Arial, sans-serif; direction: rtl; color: #222; }}
h1 {{ font-size: 18px; text-align: center; }}
.meta {{ margin-bottom: 12px; font-size: 12px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
th, td {{ border: 1px solid #999; padding: 5px; text-align: right; }}
th {{ background: #eee; }}
tfoot td {{ font-weight: bold; }}
</style></head><body>
<h1>تقرير الشحنات الشهري</h1>
<div class="meta">المحطة: {html.escape(str(report["station_name"]))} &nbsp;|&nbsp;
الشهر: {report["year"]}-{report["month"]:02d}</div>
<table><thead><tr><th>رقم الفاتورة</th><th>التاريخ</th><th>كمية الفاتورة (لتر)</th><th>الحالة</th></tr></thead>
<tbody>{body}</tbody>
<tfoot><tr><td colspan="2">الإجمالي ({report["totals"]["count"]} شحنة)</td>
<td>{report["totals"]["total_invoiced_qty"]:,.2f}</td><td></td></tr></tfoot></table>
</body></html>"""


# ---- report 2: company-only, includes measurement and deposit balance ------

@frappe.whitelist()
def shipments_monthly_company(month=None, year=None, station=None):
	_require_roles(COMPANY_ROLES)
	month, year = _validate_period(month, year)
	station = _resolve_station(station)
	rows = _rows(station, year, month, COMPANY_FIELDS)
	settings = get_company_settings(station)
	deposits = []
	if settings["deposits_enabled"]:
		for dep in frappe.get_all(
			"Station Deposit", filters={"station": station},
			fields=["name", "invoice_number", "invoice_date", "deposit_amount"],
		):
			deposits.append({
				"name": dep.name,
				"invoice_number": dep.invoice_number,
				"invoice_date": str(dep.invoice_date or ""),
				"deposit_amount": float(dep.deposit_amount or 0),
				"balance": get_deposit_balance(dep.name),
			})
	return {
		"rows": rows,
		"totals": _totals(rows),
		"station": station,
		"station_name": frappe.db.get_value("Station", station, "station_name") or station,
		"month": month,
		"year": year,
		"deposits_enabled": bool(settings["deposits_enabled"]),
		"deposits": deposits,
		"deposit_balance_total": sum(float(d["balance"] or 0) for d in deposits),
	}


@frappe.whitelist()
def get_deposit_balance_record(station=None):
	"""Company-only chronological balance record: deposits and arrival deductions."""
	_require_roles(COMPANY_ROLES)
	station = _resolve_station(station)
	record = get_station_deposit_balance(station)
	record["station"] = station
	record["station_name"] = frappe.db.get_value("Station", station, "station_name") or station
	return record


# ---- report 3: company-only exception list ---------------------------------

@frappe.whitelist()
def shipments_anomalies(station=None):
	_require_roles(COMPANY_ROLES)
	station = _resolve_station(station)
	settings = get_company_settings(station)
	tolerance = float(settings["shortage_gap_tolerance_liters"] or 0)
	pending_days = cint(settings["pending_invoice_alert_days"])
	cutoff = add_days(today(), -pending_days)

	rows = frappe.get_all(
		"Shipment", filters={"station": station},
		fields=[
			"name", "invoice_number", "manual_invoice_number", "invoice_source",
			"invoice_status", "shipment_date", "invoiced_qty", "measured_qty",
			"stated_shortage", "measured_shortage", "shortage_gap", "received_unmeasured",
		],
		order_by="shipment_date desc",
	)
	out = []
	for row in rows:
		reasons = []
		if row.invoice_source == "company" and not row.invoice_number:
			reasons.append({
				"code": "missing_invoice_number",
				"message": _("رقم الفاتورة مفقود"),
			})
		if (
			row.invoice_source == "manual"
			and row.invoice_status == "pending_number"
			and getdate(row.shipment_date) <= getdate(cutoff)
		):
			reasons.append({
				"code": "manual_invoice_pending",
				"message": _("فاتورة يدوية بانتظار الرقم الرسمي"),
			})
		if row.shortage_gap is not None and abs(float(row.shortage_gap)) > tolerance:
			reasons.append({
				"code": "shortage_gap_over_tolerance",
				"message": _("فرق العجز يتجاوز الحد المسموح"),
			})
		if row.received_unmeasured:
			reasons.append({
				"code": "received_unmeasured",
				"message": _("استلام دون قياس"),
			})
		if reasons:
			item = dict(row)
			item["reasons"] = reasons
			out.append(item)
	return {
		"rows": out,
		"totals": {"count": len(out)},
		"station": station,
		"station_name": frappe.db.get_value("Station", station, "station_name") or station,
		"tolerance_liters": tolerance,
		"pending_invoice_alert_days": pending_days,
	}
