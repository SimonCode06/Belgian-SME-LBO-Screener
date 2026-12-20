"""The deal type: from the ownership in the annual report (text pass), unless the analyst overrides it.

Gemini classifies the owner (eigendom.type, with a quote); Python maps that to Primary, Carve-out,
Secondary or Unknown. The analyst can decide otherwise in assumpties/<enterprise number>_FY<year>_dealtype.json,
for example:

    {"deal_type": "Primary", "reden": "GREEN HILL I bv is de holding van de oprichters"}

The override always wins from the AI and is shown with its reason, so the output always says that a
person decided. The file is never written by the tool: only the analyst creates it.
"""
import json
import re

from . import config, labels

TOEGELATEN = (labels.DEAL_PRIMARY, labels.DEAL_CARVE_OUT, labels.DEAL_SECONDARY)


def override_pad(ondernemingsnummer, boekjaar):
	"""Next to the ledger: assumpties/<number without dots>_FY<year>_dealtype.json."""
	nummer = re.sub(r"\D", "", str(ondernemingsnummer))
	return config.SNAPSHOT_FOLDER / f"{nummer}_FY{boekjaar}_dealtype.json"


def laad_override(pad):
	"""{deal_type, reden} or None without a file. An invalid file raises ValueError: it is never ignored silently."""
	if not pad.exists():
		return None
	try:
		data = json.loads(pad.read_text(encoding="utf-8"))
	except (OSError, ValueError) as fout:
		raise ValueError(f"{pad.name}: {fout}") from None
	if not isinstance(data, dict) or "deal_type" not in data:
		raise ValueError(f"{pad.name}: 'deal_type' is missing (one of {', '.join(TOEGELATEN)})")
	if data["deal_type"] not in TOEGELATEN:
		raise ValueError(f"{pad.name}: deal_type {data['deal_type']!r} is not one of {', '.join(TOEGELATEN)}")
	reden = data.get("reden")
	if not isinstance(reden, str) or not reden.strip():
		raise ValueError(f"{pad.name}: 'reden' is missing: an override always states why")
	return {"deal_type": data["deal_type"], "reden": reden.strip()}


def bepaal(eigendom, override=None):
	"""(deal type, note). The override wins; otherwise the ownership type from the text pass."""
	if override:
		return override["deal_type"], labels.DEAL_OVERRIDE.format(deal=override["deal_type"], reason=override["reden"])
	eigendom = eigendom or {}
	soort = labels.DEAL_TYPES.get(eigendom.get("type"), labels.DEAL_UNKNOWN)
	moeder = eigendom.get("moederonderneming") or labels.TEXT_UNKNOWN
	notitie = labels.DEAL_NOTE_PER_EIGENDOM.get(eigendom.get("type"), labels.DEAL_NOTE[soort])
	return soort, notitie.format(parent=moeder, parent_text=f" ({moeder})" if eigendom.get("moederonderneming") else "")
