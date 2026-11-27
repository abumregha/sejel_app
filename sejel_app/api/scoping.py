import frappe

# A Sejel Company user is scoped to a LIST of stations (all stations of their
# marketing company). An unbound company user gets an empty list, which every
# consumer below treats as "no access" — fail closed, never all stations.
# Existing station-bound roles keep returning a single station name or None.


def is_company_user(user=None):
	"""True for a Sejel Company user who is not also a System Manager."""
	roles = frappe.get_roles(user or frappe.session.user)
	return (
		"Sejel Company" in roles
		and "System Manager" not in roles
		and "Sejel Manager" not in roles
	)


def company_stations(user=None):
	"""Stations owned by the user's marketing company; [] if unbound.

	Returns None for users that are not Sejel Company users.
	"""
	if not is_company_user(user):
		return None
	company = frappe.db.get_value("User", user or frappe.session.user, "sejel_company")
	if not company:
		return []
	return frappe.get_all("Station", filters={"marketing_company": company}, pluck="name") or []


def resolve_company_request(requested=None, required=False):
	"""Resolve a requested station for a company user, failing closed.

	Non-company callers get None so their existing behaviour is unchanged.
	"""
	scope = company_stations()
	if scope is None:
		return None
	if not scope:
		frappe.throw("غير مصرح لك بالوصول إلى بيانات المحطات", frappe.PermissionError)
	if requested and requested not in scope:
		frappe.throw("غير مصرح لك بالوصول إلى بيانات محطة أخرى", frappe.PermissionError)
	if requested:
		return requested
	if len(scope) == 1:
		return scope[0]
	if required:
		frappe.throw("المحطة مطلوبة", frappe.ValidationError)
	return None


def _names_in(doctype, field, stations):
	"""Parent ids whose `field` points at one of the given stations."""
	if not stations:
		return [""]
	rows = frappe.get_all(doctype, filters={field: ["in", stations]}, pluck="name")
	return rows or [""]


def scoped_station():
	"""The station name this user is bound to, or None.

	Opt-in scoping (client request: "users — not owner or admin — should only
	view a certain station"). Admins (System Manager) and owners/managers
	(Sejel Manager) are never scoped. Everyone else is scoped only when a
	`sejel_station` is set on their User record — users without a binding keep
	today's behavior (all stations), so nobody gets locked out by default.
	"""
	user = frappe.session.user
	if user in ("Administrator", "Guest"):
		return None
	if "System Manager" in frappe.get_roles(user):
		return None
	if "Sejel Manager" in frappe.get_roles(user):
		return None
	if is_company_user(user):
		# List of allowed stations; [] means no access at all.
		return company_stations(user)
	return frappe.db.get_value("User", user, "sejel_station") or None


# Doctypes that carry their own `station` link — the filter can be injected
# directly. Everything else resolves through a parent (shift/tank/machine/…).
DIRECT_STATION_DOCTYPES = {
	"Station", "Island", "Machine", "Tank", "Employee", "Shift Definition",
	"Shift", "Expense", "Expense Category", "Voucher Settlement",
	"Reconciliation", "Delivery Request", "Tank Transfer",
	"Fuel Reconciliation", "Station Deposit", "Shipment",
}


def _names(doctype, field, value):
	rows = frappe.get_all(doctype, filters={field: value}, pluck="name")
	return rows or [""]  # [""] matches nothing but keeps SQL valid


# Shift-child doctypes that carry no station link of their own. An explicit
# `?station=` on one of these used to be DROPPED as an unknown column, and the
# caller then received every row in the site while the response looked filtered.
# That is the same defect that deleted all 32 Meter Readings on 2026-10-03.
SHIFT_CHILD_DOCTYPES = {"Meter Reading", "Cash Collection", "Voucher", "POS Record"}


# Doctypes whose categories/options should include global (unassigned) rows
# when listed in a station context. Expense categories can be shared/global
# (station is null/empty) or station-specific; scoping to one station must not
# hide the shared ones.
STATION_OR_GLOBAL_DOCTYPES = {"Expense Category"}


def explicit_station_filter(doctype, station):
	"""Translate an explicit `?station=` into filters the doctype can honour.

	Returns None when the doctype has no path to a station, so the caller can
	keep its existing "ignore and record" behaviour for genuinely unknown keys.
	"""
	if not station:
		return None
	if doctype == "Station":
		return {"name": station}
	if doctype in STATION_OR_GLOBAL_DOCTYPES:
		return {"_station_or_global": station}
	if doctype in DIRECT_STATION_DOCTYPES:
		return {"station": station}
	if doctype in SHIFT_CHILD_DOCTYPES:
		return {"shift": ["in", _names("Shift", "station", station)]}
	if doctype == "Shift Fuel Summary":
		return {"reconciliation": ["in", _names("Reconciliation", "station", station)]}
	if doctype == "Tank Reading":
		return {"tank": ["in", _names("Tank", "station", station)]}
	if doctype == "Meter":
		return {"machine": ["in", _names("Machine", "station", station)]}
	return None


def _apply_company_filters(doctype, filters, stations):
	"""Force a company user's station allow-list onto a list query."""
	filters = dict(filters or {})
	if doctype == "Station":
		filters["name"] = ["in", stations]
	elif doctype in STATION_OR_GLOBAL_DOCTYPES:
		# No shared/global rows for company users: fail closed.
		filters["station"] = ["in", stations]
	elif doctype in DIRECT_STATION_DOCTYPES:
		filters["station"] = ["in", stations]
	elif doctype in ("Meter Reading", "Cash Collection", "Voucher", "POS Record"):
		filters["shift"] = ["in", _names_in("Shift", "station", stations)]
	elif doctype == "Shift Fuel Summary":
		filters["reconciliation"] = ["in", _names_in("Reconciliation", "station", stations)]
	elif doctype == "Tank Reading":
		filters["tank"] = ["in", _names_in("Tank", "station", stations)]
	elif doctype == "Meter":
		filters["machine"] = ["in", _names_in("Machine", "station", stations)]
	return filters


def apply_to_filters(doctype, filters):
	"""Force the station filter onto a filters dict for station-bound users.

	Doctypes with a station link get `station` injected directly (a user-supplied
	station param cannot override scoping). Child doctypes are filtered through
	their parent's ids. Doctypes with no path to a station are left untouched.
	"""
	station = scoped_station()
	if isinstance(station, list):
		return _apply_company_filters(doctype, filters, station)
	if not station:
		return filters
	filters = dict(filters or {})

	if doctype == "Station":
		# the station IS the document — scope on its name
		filters["name"] = station
	elif doctype in STATION_OR_GLOBAL_DOCTYPES:
		# Bound to one station but shared/global (unassigned) rows must remain visible.
		filters.pop("station", None)
		filters["_station_or_global"] = station
	elif doctype in DIRECT_STATION_DOCTYPES:
		filters["station"] = station
	elif doctype in ("Meter Reading", "Cash Collection", "Voucher", "POS Record"):
		filters["shift"] = ["in", _names("Shift", "station", station)]
	elif doctype == "Shift Fuel Summary":
		filters["reconciliation"] = ["in", _names("Reconciliation", "station", station)]
	elif doctype == "Tank Reading":
		filters["tank"] = ["in", _names("Tank", "station", station)]
	elif doctype == "Meter":
		filters["machine"] = ["in", _names("Machine", "station", station)]
	return filters


STATION_CHILD_RESOURCES = {
	# resources whose station is reached through a parent link
	"cash-collections": ("shift", "Shift", "station"),
	"vouchers": ("shift", "Shift", "station"),
	"pos-records": ("shift", "POS Record", None),  # POS Record has no station field
	"meter-readings": ("meter", "Meter", None),    # Meter has no station field
}


# Reference data with no station link — readable by everyone.
GLOBAL_DOCTYPES = {"Fuel Type", "Fuel Price", "Marketing Company", "Voucher Category"}


def _doc_field(doctype, name, field):
	"""Read one field, but only if the doctype actually carries it.

	Meter Reading's station is its SHIFT's station — the doctype has no
	`station` column of its own. Asking for one anyway is an UndefinedColumn
	that surfaced as HTTP 500 on every reading correction made by a
	station-bound user: admins and managers skip the scoping check entirely, so
	the only people who could correct a reading were the people who never saw
	the failure (live report 2026-10-10).
	"""
	if not frappe.get_meta(doctype).has_field(field):
		return None
	return frappe.db.get_value(doctype, name, field)


def _resolve_doc_station(doctype, name):
	"""Find the station a document belongs to, following its parent chain."""
	if doctype == "Meter":
		# Meter has no station: meter → machine → island → station
		machine = _doc_field("Meter", name, "machine")
		island = _doc_field("Machine", machine, "island") if machine else None
		return _doc_field("Island", island, "station") if island else None
	if doctype == "Tank Reading":
		tank = _doc_field("Tank Reading", name, "tank")
		return _doc_field("Tank", tank, "station") if tank else None
	doc_station = _doc_field(doctype, name, "station")
	if doc_station is None:
		# child-of-shift docs (cash collections, vouchers, POS, readings):
		# resolve through the parent shift's station
		parent = _doc_field(doctype, name, "shift")
		if parent:
			doc_station = _doc_field("Shift", parent, "station")
	if doc_station is None and doctype == "Shift Fuel Summary":
		recon = _doc_field("Shift Fuel Summary", name, "reconciliation")
		if recon:
			doc_station = _doc_field("Reconciliation", recon, "station")
	return doc_station


def check_station(doctype, name):
	"""Raise if a station-bound user reads/writes a doc outside their station."""
	station = scoped_station()
	if isinstance(station, list):
		if doctype in GLOBAL_DOCTYPES:
			return
		doc_station = name if doctype == "Station" else _resolve_doc_station(doctype, name)
		if doc_station not in station:
			frappe.throw("غير مصرح لك بالوصول إلا لبيانات شركتك", frappe.PermissionError)
		return
	if not station:
		return
	if doctype in GLOBAL_DOCTYPES:
		return
	if doctype == "Station":
		if name != station:
			frappe.throw("غير مصرح لك بالوصول إلا لمحطتك", frappe.PermissionError)
		return
	doc_station = _resolve_doc_station(doctype, name)
	if doc_station != station:
		frappe.throw("غير مصرح لك بالوصول إلا لبيانات محطتك", frappe.PermissionError)


def payload_station(doctype, data):
	"""The station a create/update PAYLOAD points at, or None if not derivable.

	Reads (`check_station`) guard the document that already exists. The write
	paths in views.py never called it — a station-bound supervisor could POST a
	Tank Transfer, or a bound finance user an Expense, with `station` set to
	someone else's station, and it was accepted (round 4, 2026-10-03). This is
	the same question asked BEFORE the row exists.
	"""
	if doctype in DIRECT_STATION_DOCTYPES:
		return data.get("station")
	if doctype in SHIFT_CHILD_DOCTYPES:
		shift = data.get("shift")
		return frappe.db.get_value("Shift", shift, "station") if shift else None
	if doctype == "Shift Fuel Summary":
		recon = data.get("reconciliation")
		return frappe.db.get_value("Reconciliation", recon, "station") if recon else None
	if doctype == "Tank Reading":
		tank = data.get("tank")
		return frappe.db.get_value("Tank", tank, "station") if tank else None
	if doctype == "Meter":
		machine = data.get("machine")
		return frappe.db.get_value("Machine", machine, "station") if machine else None
	return None


def check_station_payload(doctype, data):
	"""Raise if a station-bound user points a create/update at another station.

	Silence-safe: a payload that names no station is left to the doctype's own
	mandatory/link validation, but a payload that DOES name one must name the
	user's own.
	"""
	station = scoped_station()
	if isinstance(station, list):
		if not data or doctype in GLOBAL_DOCTYPES:
			return
		target = payload_station(doctype, data)
		if target is not None and target not in station:
			frappe.throw("غير مصرح لك بحفظ بيانات تخص شركة أخرى", frappe.PermissionError)
		return
	if not station or not data:
		return
	if doctype in GLOBAL_DOCTYPES:
		return
	target = payload_station(doctype, data)
	if target is None:
		return
	if target != station:
		frappe.throw("غير مصرح لك بحفظ بيانات تخص محطة أخرى", frappe.PermissionError)
