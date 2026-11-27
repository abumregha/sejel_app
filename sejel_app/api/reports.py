import frappe
from frappe.utils import getdate, cint

from .scoping import scoped_station
from .shipments import COMPANY_ROLES, _require_roles


def _station_name(station):
	return frappe.db.get_value("Station", station, "station_name") or station


def _resolve_station(doctype, name):
	if doctype == "Station":
		return name
	return frappe.db.get_value(doctype, name, "station")


def _resolve_report_stations(station=None):
	"""Resolve stations for reports with isolation: explicit station > bound station.

	Each station is an isolated entity; reports must not mix stations unless
	explicitly designed to (none currently). Bound users are restricted to their
	station; unscoped users (admin/manager/finance) operate on the selected station.
	"""
	bound = scoped_station()
	if isinstance(bound, list):
		# Company scope: fail closed when unbound, confine to own stations.
		if not bound:
			frappe.throw("غير مصرح لك بالوصول إلى بيانات المحطات", frappe.PermissionError)
		if station and station not in bound:
			frappe.throw("غير مصرح لك بالوصول إلا لبيانات شركتك", frappe.PermissionError)
		return [station] if station else bound
	if bound:
		if station and station != bound:
			frappe.throw("غير مصرح لك بالوصول إلا لبيانات محطتك", frappe.PermissionError)
		return [bound]
	if station:
		if not frappe.db.exists("Station", station):
			frappe.throw("المحطة غير موجودة")
		return [station]
	# No explicit station and no binding: return empty to avoid accidental cross-station mixing.
	# Frontend (global station selector) should always provide a station.
	return []


def monthly_report(year, month, station=None):
	"""Monthly financial report from Reconciliation (the money source of truth).

	Station-isolated: reports data for the selected/bound station only (no cross-station mixing).
	"""
	year, month = cint(year), cint(month)
	if not year or not month or month < 1 or month > 12:
		frappe.throw("Year and month required")

	start = getdate("{}-{:02d}-01".format(year, month))
	if month == 12:
		end = getdate("{}-12-31".format(year))
	else:
		end = getdate("{}-{:02d}-01".format(year, month + 1))

	stations = _resolve_report_stations(station)
	if not stations:
		return {
			"year": year, "month": month, "total_liters": 0,
			"total_expected_sales": 0, "total_collected": 0,
			"total_expenses": 0, "net_cash": 0, "total_shifts": 0,
			"difference": 0, "stations": [], "station_required": True,
		}

	rows = frappe.db.sql(
		"""SELECT r.station,
			COUNT(*) AS shifts,
			SUM(r.total_liters) AS liters,
			SUM(r.expected_sales) AS expected_sales,
			SUM(r.total_cash) AS cash,
			SUM(r.total_vouchers) AS vouchers,
			SUM(r.total_pos) AS pos,
			SUM(r.total_collection) AS collected,
			SUM(r.total_expenses) AS expenses,
			SUM(r.net_cash) AS net_cash,
			SUM(r.difference) AS difference
		FROM `tabReconciliation` r
		JOIN `tabShift` s ON s.name = r.shift
		WHERE r.station IN %s AND s.date >= %s AND s.date < %s
		GROUP BY r.station""",
		(tuple(stations), start, end),
		as_dict=True,
	)

	# Per-fuel-type breakdown (mirrors Shift Fuel Summary rows) for the
	# printable monthly report's second table.
	fuel_rows = frappe.db.sql(
		"""SELECT fs.fuel_type,
			SUM(fs.liters_sold) AS liters,
			SUM(fs.expected_sales) AS expected_sales
		FROM `tabShift Fuel Summary` fs
		JOIN `tabReconciliation` r ON r.name = fs.reconciliation
		JOIN `tabShift` s ON s.name = r.shift
		WHERE r.station IN %s AND s.date >= %s AND s.date < %s
		GROUP BY fs.fuel_type""",
		(tuple(stations), start, end),
		as_dict=True,
	)
	fuel_breakdown = [
		{
			"fuel_type": f.fuel_type,
			"liters": float(f.liters or 0),
			"expected_sales": float(f.expected_sales or 0),
		}
		for f in fuel_rows
	]

	by_station = {r.station: r for r in rows}
	stations_data = []
	totals = dict(liters=0, expected_sales=0, collected=0, expenses=0, net_cash=0, difference=0, shifts=0)
	for s in stations:
		r = by_station.get(s)
		stations_data.append({
			"id": s,
			"name": _station_name(s),
			"shifts": r.shifts if r else 0,
			"liters": float(r.liters or 0) if r else 0,
			"expected_sales": float(r.expected_sales or 0) if r else 0,
			"cash": float(r.cash or 0) if r else 0,
			"vouchers": float(r.vouchers or 0) if r else 0,
			"pos": float(r.pos or 0) if r else 0,
			"collected": float(r.collected or 0) if r else 0,
			"expenses": float(r.expenses or 0) if r else 0,
			"net_cash": float(r.net_cash or 0) if r else 0,
			"difference": float(r.difference or 0) if r else 0,
		})
		for k in totals:
			if k == "shifts":
				totals[k] += (r.shifts if r else 0)
			else:
				totals[k] += float(getattr(r, k, 0) or 0) if r else 0

	return {
		"year": year, "month": month,
		"total_liters": totals["liters"],
		"total_expected_sales": totals["expected_sales"],
		"total_collected": totals["collected"],
		"total_expenses": totals["expenses"],
		"net_cash": totals["net_cash"],
		"difference": totals["difference"],
		"total_shifts": totals["shifts"],
		"fuel_breakdown": fuel_breakdown,
		"stations": stations_data,
	}


def daily_report(date, station=None):
	"""Daily report with REAL money numbers from Reconciliation.

	Station-isolated: reports data for the selected/bound station only.
	"""
	if not date:
		frappe.throw("Date required")
	d = getdate(date)

	stations = _resolve_report_stations(station)
	rows = frappe.db.sql(
		"""SELECT r.station,
			COUNT(*) AS shifts,
			SUM(r.total_liters) AS liters,
			SUM(r.expected_sales) AS expected_sales,
			SUM(r.total_collection) AS collected,
			SUM(r.difference) AS difference
		FROM `tabReconciliation` r
		JOIN `tabShift` s ON s.name = r.shift
		WHERE r.station IN %s AND s.date = %s
		GROUP BY r.station""",
		(tuple(stations), d),
		as_dict=True,
	) if stations else []

	by_station = {r.station: r for r in rows}
	stations_data = []
	tot = dict(liters=0.0, expected=0.0, collected=0.0, difference=0.0, shifts=0)
	for s in stations:
		r = by_station.get(s)
		stations_data.append({
			"id": s,
			"name": _station_name(s),
			"shifts": r.shifts if r else 0,
			"liters": float(r.liters or 0) if r else 0,
			"expected_sales": float(r.expected_sales or 0) if r else 0,
			"collected": float(r.collected or 0) if r else 0,
			"difference": float(r.difference or 0) if r else 0,
		})
		if r:
			tot["liters"] += float(r.liters or 0)
			tot["expected"] += float(r.expected_sales or 0)
			tot["collected"] += float(r.collected or 0)
			tot["difference"] += float(r.difference or 0)
			tot["shifts"] += r.shifts

	return {
		"date": str(d),
		"total_liters": tot["liters"],
		"total_expected_sales": tot["expected"],
		"total_collected": tot["collected"],
		"difference": tot["difference"],
		"total_shifts": tot["shifts"],
		"stations": stations_data,
	}


def export_station_excel(view="station", name=""):
	"""Excel export of station data (client request): a full Station workbook
	(overview, shifts, reconciliations, tanks, deliveries), a Reconciliation
	detail, or a Shift detail — RTL sheets with Arabic headers.

	GET /api/export/?view=station|reconciliation|shift&name=<docname>
	Returns an .xlsx attachment.
	"""
	import io
	from openpyxl import Workbook
	from openpyxl.styles import Font, PatternFill, Alignment
	from openpyxl.utils import get_column_letter
	from werkzeug.wrappers import Response

	view = (view or "station").strip()
	if view not in ("station", "reconciliation", "shift"):
		frappe.throw("Unknown export view: {}".format(view))
	if not name:
		frappe.throw("Missing record name")

	# Map view → doctype and enforce station scoping before touching data.
	doctype = {"station": "Station", "reconciliation": "Reconciliation", "shift": "Shift"}[view]
	if not frappe.db.exists(doctype, name):
		frappe.throw("غير موجود: {}".format(name), frappe.DoesNotExistError)
	resolved = _resolve_station(doctype, name)
	if resolved is None:
		# Reconciliation/Shift always carry station; guard anyway
		frappe.throw("Cannot resolve station for export")
	scoped = scoped_station()
	if isinstance(scoped, list):
		if not scoped or resolved not in scoped:
			frappe.throw("غير مصرح لك بتصدير بيانات محطة أخرى", frappe.PermissionError)
	elif scoped and resolved != scoped:
		frappe.throw("غير مصرح لك بتصدير بيانات محطة أخرى", frappe.PermissionError)

	wb = Workbook()
	hdr_font = Font(bold=True, color="FFFFFF")
	hdr_fill = PatternFill("solid", fgColor="1F2937")

	def sheet(title, headers, rows):
		ws = wb.create_sheet(title)
		ws.sheet_view.rightToLeft = True
		ws.append(headers)
		for c in ws[1]:
			c.font = hdr_font
			c.fill = hdr_fill
			c.alignment = Alignment(horizontal="center")
		for row in rows:
			ws.append(row)
		for idx, h in enumerate(headers, start=1):
			width = max(
				[len(str(h)) * 1.6]
				+ [len(str(r[idx - 1])) + 4 for r in rows[:40] if idx - 1 < len(r)]
			)
			ws.column_dimensions[get_column_letter(idx)].width = min(max(width, 10), 45)
		if rows:
			ws.freeze_panes = "A2"
		return ws

	def kv_sheet(title, pairs):
		ws = wb.create_sheet(title)
		ws.sheet_view.rightToLeft = True
		ws.append(["البند", "القيمة"])
		for c in ws[1]:
			c.font = hdr_font
			c.fill = hdr_fill
		for row in pairs:
			ws.append(row)
		ws.column_dimensions["A"].width = 28
		ws.column_dimensions["B"].width = 40
		return ws

	if view == "reconciliation":
		recon = frappe.get_doc("Reconciliation", name)
		kv_sheet("التسوية", [
			("المحطة", _station_name(recon.station)),
			("المناوبة", recon.shift),
			("إجمالي اللترات", float(recon.total_liters or 0)),
			("المبيعات المتوقعة", float(recon.expected_sales or 0)),
			("النقدية", float(recon.total_cash or 0)),
			("الكوبونات", float(recon.total_vouchers or 0)),
			("POS", float(recon.total_pos or 0)),
			("إجمالي التحصيل", float(recon.total_collection or 0)),
			("المصروفات النقدية", float(recon.total_expenses or 0)),
			("صافي النقدية", float(recon.net_cash or 0)),
			("الفرق", float(recon.difference or 0)),
			("نوع الفرق", recon.difference_type),
			("الحالة", recon.status),
		])
		sheet("حسب نوع الوقود",
			["نوع الوقود", "اللترات", "سعر اللتر", "المبيعات المتوقعة"],
			[[s.fuel_type, float(s.liters_sold or 0), float(s.unit_price or 0), float(s.expected_sales or 0)]
			 for s in recon.get("fuel_summaries", [])])
	elif view == "shift":
		sh = frappe.get_doc("Shift", name)
		kv_sheet("المناوبة", [
			("المحطة", _station_name(sh.station)),
			("التاريخ", str(sh.date or "")),
			("الحالة", sh.status),
			("من", str(sh.start_time or "")),
			("إلى", str(sh.end_time or "")),
		])
		readings = frappe.get_all("Meter Reading", filters={"shift": name},
			fields=["meter", "attendant", "start_reading", "end_reading", "liters_sold", "recorded_at"])
		meter_codes = dict(frappe.get_all("Meter", pluck=["name", "meter_code"]))
		sheet("قراءات العدادات",
			["العداد", "المناوب", "الافتتاحية", "الختامية", "اللترات", "الوقت"],
			[[meter_codes.get(r.meter, r.meter), r.attendant or "",
			  float(r.start_reading or 0), float(r.end_reading or 0) if r.end_reading else "",
			  float(r.liters_sold or 0), str(r.recorded_at or "")] for r in readings])
		for title, dt, amt in (("التحصيل النقدي", "Cash Collection", "amount"),
							   ("الكوبونات", "Voucher", "total_value"),
							   ("الدفع الإلكتروني", "POS Record", "total_amount")):
			rows = frappe.get_all(dt, filters={"shift": name, "is_cancelled": 0},
				fields=[amt, "creation"])
			sheet(title, ["المبلغ", "الوقت"],
				[[float(r[amt] or 0), str(r.creation or "")] for r in rows])
	else:
		station = frappe.get_doc("Station", name)
		kv_sheet("نظرة عامة", [
			("اسم المحطة", station.station_name),
			("العنوان", station.address or ""),
			("الحالة", station.status),
			("نوع العلاقة", station.relationship_type or ""),
			("وقت إقفال اليوم", str(station.day_close_time or "")),
			("تاريخ التصدير", frappe.utils.now()),
		])
		shifts = frappe.get_all("Shift", filters={"station": name},
			fields=["date", "shift_name", "status", "is_day_close", "start_time", "end_time"], order_by="date desc")
		sheet("المناوبات", ["التاريخ", "الاسم", "النوع", "الحالة", "من", "إلى"],
			[[str(s.date or ""), s.shift_name or "",
			  ("إقفال اليوم" if s.is_day_close else "مناوبة موظف"),
			  s.status, str(s.start_time or ""), str(s.end_time or "")] for s in shifts])
		recons = frappe.get_all("Reconciliation", filters={"station": name},
			fields=["name", "modified", "total_liters", "expected_sales", "total_cash", "total_vouchers",
				"total_pos", "total_collection", "total_expenses", "net_cash", "difference", "difference_type", "status"],
			order_by="modified desc")
		sheet("التسويات المالية",
			["التاريخ (آخر تحديث)", "اللترات", "المبيعات المتوقعة", "النقدية", "الكوبونات", "POS",
			 "التحصيل", "المصروفات", "صافي النقدية", "الفرق", "نوع الفرق", "الحالة"],
			[[str(r.modified or ""), float(r.total_liters or 0), float(r.expected_sales or 0),
			  float(r.total_cash or 0), float(r.total_vouchers or 0), float(r.total_pos or 0),
			  float(r.total_collection or 0), float(r.total_expenses or 0), float(r.net_cash or 0),
			  float(r.difference or 0), r.difference_type, r.status] for r in recons])
		tanks = frappe.get_all("Tank", filters={"station": name},
			fields=["tank_name", "fuel_type", "capacity", "current_level"])
		sheet("الخزانات", ["الخزان", "نوع الوقود", "السعة", "الحالي", "النسبة %"],
			[[t.tank_name or t.name, t.fuel_type, float(t.capacity or 0), float(t.current_level or 0),
			  round((t.current_level or 0) / t.capacity * 100, 1) if t.capacity else 0] for t in tanks])

	buf = io.BytesIO()
	wb.remove(wb.active)  # drop the default sheet
	wb.save(buf)

	resp = Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
	resp.headers["Content-Disposition"] = "attachment; filename=sejel-{}-{}.xlsx".format(view, name.replace("/", "-"))
	return resp


def monthly_balance_report(year, month, station=None):
	"""Company-only: deposits minus shipment costs. Contains money fields.

	Station-isolated: reports data for the selected/bound station only.
	"""
	_require_roles(COMPANY_ROLES)
	year, month = cint(year), cint(month)
	if not year or not month or month < 1 or month > 12:
		frappe.throw("Year and month required")

	import calendar
	last_day = calendar.monthrange(year, month)[1]
	start = getdate("{}-{:02d}-01".format(year, month))
	end = getdate("{}-{:02d}-{:02d}".format(year, month, last_day))

	stations = _resolve_report_stations(station)
	if not stations:
		return {"year": year, "month": month, "stations": [], "totals": {}, "station_required": True}

	station_rows = []
	totals = {"deposits": 0, "shipment_costs": 0, "rent": 0, "adjustments": 0, "balance": 0}

	for station in stations:
		deposits = frappe.get_all(
			"Station Deposit",
			filters=[
				["station", "=", station],
				["invoice_date", ">=", str(start)],
				["invoice_date", "<=", str(end)],
			],
			fields=["deposit_amount", "invoice_date", "invoice_number", "reference"],
		)
		total_deposits = sum(float(d.deposit_amount or 0) for d in deposits)

		# New shipment ledger: cost = invoiced_qty × unit_price on deposit-linked
		# Shipments. The old Stock Entry (rent/adjustment) ledger was removed.
		shipments = frappe.get_all(
			"Shipment",
			filters=[
				["station", "=", station],
				["deposit", "!=", ""],
				["shipment_date", ">=", str(start)],
				["shipment_date", "<=", str(end)],
			],
			fields=["invoiced_qty", "unit_price"],
		)
		shipment_costs = sum(
			float(s.invoiced_qty or 0) * float(s.unit_price or 0) for s in shipments
		)
		rent = 0
		adjustments = 0

		total_deductions = shipment_costs + rent + adjustments
		running_balance = total_deposits - total_deductions

		station_meta = frappe.db.get_value("Station", station, ["station_name", "show_rent"], as_dict=True)
		show_rent = station_meta.get("show_rent", 1) if station_meta else 1

		station_rows.append({
			"station": station,
			"station_name": _station_name(station),
			"deposits": total_deposits,
			"shipment_costs": shipment_costs,
			"rent": rent if show_rent else 0,
			"rent_hidden": not show_rent,
			"adjustments": adjustments,
			"total_deductions": total_deductions,
			"running_balance": running_balance,
		})
		totals["deposits"] += total_deposits
		totals["shipment_costs"] += shipment_costs
		totals["rent"] += rent if show_rent else 0
		totals["adjustments"] += adjustments
		totals["balance"] += running_balance

	return {
		"year": year,
		"month": month,
		"stations": station_rows,
		"totals": totals,
	}


def station_tank_summary(station=None):
	"""Total available fuel volume across all tanks for a station (station-isolated)."""
	stations = _resolve_report_stations(station)
	if not stations:
		return {"station": None, "station_name": "", "tanks": [], "fuel_type_totals": [], "grand_total_current": 0, "grand_total_capacity": 0, "station_required": True}
	station = stations[0]

	tanks = frappe.get_all(
		"Tank",
		filters={"station": station},
		fields=["name", "tank_name", "fuel_type", "capacity", "current_level"],
		order_by="fuel_type, tank_name",
	)

	fuel_type_totals = {}
	for t in tanks:
		ft = t.fuel_type or "unknown"
		if ft not in fuel_type_totals:
			fuel_type_totals[ft] = {"fuel_type": ft, "total_capacity": 0, "total_current": 0, "tank_count": 0}
		fuel_type_totals[ft]["total_capacity"] += float(t.capacity or 0)
		fuel_type_totals[ft]["total_current"] += float(t.current_level or 0)
		fuel_type_totals[ft]["tank_count"] += 1

	return {
		"station": station,
		"station_name": _station_name(station),
		"tanks": tanks,
		"fuel_type_totals": list(fuel_type_totals.values()),
		"grand_total_current": sum(float(t.current_level or 0) for t in tanks),
		"grand_total_capacity": sum(float(t.capacity or 0) for t in tanks),
	}


def daily_statement_report(station=None, year=None, month=None):
	"""Daily statement for a month (bank-statement style), station-isolated.

	Returns per-day reconciliation aggregates for the selected month with
	running/cumulative totals (statement view).
	"""
	year, month = cint(year), cint(month)
	if not year or not month or month < 1 or month > 12:
		frappe.throw("Year and month required")

	import calendar
	last_day = calendar.monthrange(year, month)[1]
	start = getdate("{}-{:02d}-01".format(year, month))
	end = getdate("{}-{:02d}-{:02d}".format(year, month, last_day))

	stations = _resolve_report_stations(station)
	if not stations:
		return {
			"station": None, "station_name": "", "year": year, "month": month,
			"rows": [], "totals": {}, "station_required": True,
		}
	station = stations[0]

	rows = frappe.db.sql(
		"""SELECT s.date AS day,
			COUNT(*) AS shifts,
			COALESCE(SUM(r.total_liters), 0) AS liters,
			COALESCE(SUM(r.expected_sales), 0) AS expected_sales,
			COALESCE(SUM(r.total_cash), 0) AS cash,
			COALESCE(SUM(r.total_vouchers), 0) AS vouchers,
			COALESCE(SUM(r.total_pos), 0) AS pos,
			COALESCE(SUM(r.total_collection), 0) AS collected,
			COALESCE(SUM(r.total_expenses), 0) AS expenses,
			COALESCE(SUM(r.net_cash), 0) AS net_cash,
			COALESCE(SUM(r.difference), 0) AS difference
		FROM `tabReconciliation` r
		JOIN `tabShift` s ON s.name = r.shift
		WHERE r.station = %s AND s.date >= %s AND s.date <= %s
		GROUP BY s.date
		ORDER BY s.date""",
		(station, start, end),
		as_dict=True,
	)

	out = []
	run_collected = 0.0
	run_net = 0.0
	run_diff = 0.0
	run_liters = 0.0
	run_expected = 0.0
	totals = {
		"shifts": 0, "liters": 0.0, "expected_sales": 0.0, "cash": 0.0, "vouchers": 0.0,
		"pos": 0.0, "collected": 0.0, "expenses": 0.0, "net_cash": 0.0, "difference": 0.0,
	}
	for r in rows:
		liters = float(r.liters or 0)
		expected = float(r.expected_sales or 0)
		cash = float(r.cash or 0)
		vouchers = float(r.vouchers or 0)
		pos = float(r.pos or 0)
		collected = float(r.collected or 0)
		expenses = float(r.expenses or 0)
		net_cash = float(r.net_cash or 0)
		difference = float(r.difference or 0)
		run_liters += liters
		run_expected += expected
		run_collected += collected
		run_net += net_cash
		run_diff += difference
		out.append({
			"date": str(r.day),
			"shifts": int(r.shifts or 0),
			"liters": liters,
			"expected_sales": expected,
			"cash": cash,
			"vouchers": vouchers,
			"pos": pos,
			"collected": collected,
			"expenses": expenses,
			"net_cash": net_cash,
			"difference": difference,
			"running_collected": run_collected,
			"running_net_cash": run_net,
			"running_difference": run_diff,
		})
		totals["shifts"] += int(r.shifts or 0)
		totals["liters"] += liters
		totals["expected_sales"] += expected
		totals["cash"] += cash
		totals["vouchers"] += vouchers
		totals["pos"] += pos
		totals["collected"] += collected
		totals["expenses"] += expenses
		totals["net_cash"] += net_cash
		totals["difference"] += difference

	return {
		"station": station,
		"station_name": _station_name(station),
		"year": year,
		"month": month,
		"rows": out,
		"totals": totals,
	}


