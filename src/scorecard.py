"""The scorecard (0-100) and the covenant buffer behind the assessment.

Seven components, each scored linearly between a 0-threshold and a 100-threshold from config, with
weights from config. Every component carries its reason, so the label can be explained. All inputs
come from the filing and the screening case: a new AI snapshot cannot change the score.

Covenant buffer: a credit measure, not a price test. At the market financing for the company's size
(entry = exit and senior from the multiple table), the largest lasting EBITDA decline versus Screening
Base (the same % in years 1-5) at which every covenant holds every year. The price only counts in the
score, through Price Headroom.
"""
import math
from dataclasses import replace

from . import assumpties, citaten, config, labels, structurering
from .lbo_model import bereken_lbo, standaard_structuur


def _getal(waarde):
	try:
		waarde = float(waarde)
	except (TypeError, ValueError):
		return float("nan")
	return waarde


def lineair(waarde, nul, vol):
	"""0 at the 0-threshold, 100 at the 100-threshold, linear in between (also when nul > vol)."""
	waarde = _getal(waarde)
	if math.isnan(waarde):
		return 0.0
	deel = (waarde - nul) / (vol - nul)
	return max(0.0, min(1.0, deel)) * 100


def _citaat_aandeel(rij):
	"""(verified quotes, checkable quotes) of the text pass."""
	items = [*(rij.get("AI_Normalisaties") or []), *(rij.get("AI_Red_Flags") or [])]
	if rij.get("AI_Eigendom"):
		items.append(rij["AI_Eigendom"])
	gecontroleerd = [item.get("citaat_status") for item in items if item.get("citaat_status") in (
		citaten.GEVERIFIEERD, citaten.ANDERE_PAGINA, citaten.NIET_GEVONDEN
	)]
	return sum(citaten.is_geverifieerd(status) for status in gecontroleerd), len(gecontroleerd)


def componenten(rij):
	"""[{sleutel, label, gewicht, score, reden}] in the order of config.SCORE_GEWICHTEN."""
	g = config.SCORE_GEWICHTEN
	uit = []

	def voeg(sleutel, score, reden):
		uit.append({"sleutel": sleutel, "label": labels.SCORE_LABELS[sleutel], "gewicht": g[sleutel], "score": score, "reden": reden})

	capaciteit = _getal(rij.get("Debt_Capacity_Multiple"))
	voeg(
		"debt_capacity",
		lineair(capaciteit, *config.SCORE_DEBT_CAPACITY),
		labels.SCORE_REASON_CAPACITY.format(x=0.0 if math.isnan(capaciteit) else capaciteit, binding=rij.get("Debt_Capacity_Bindend") or "-"),
	)

	status = rij.get("ATP_Status")
	if status == labels.ATP_CAP:
		voeg("headroom", 100.0, labels.SCORE_REASON_HEADROOM_CAP)
	elif status == labels.ATP_OK:
		headroom = _getal(rij["ATP_Headroom_Pct"])
		voeg("headroom", lineair(headroom, *config.SCORE_HEADROOM_PCT), labels.SCORE_REASON_HEADROOM.format(
			pct=headroom, multiple=_getal(rij["ATP_Max_Entry_Multiple"]), indicative=_getal(rij["Instap_Multiple"])
		))
	else:
		voeg("headroom", 0.0, str(status or labels.ATP_NA))

	conversie, schommeling = _getal(rij.get("Hist_Cash_Conversion_Pct")), _getal(rij.get("Hist_Marge_Schommeling_pp"))
	voeg(
		"cashflow",
		(lineair(conversie, *config.SCORE_CASH_CONVERSIE_PCT) + lineair(schommeling, *config.SCORE_MARGE_SCHOMMELING_PP)) / 2,
		labels.SCORE_REASON_CASHFLOW.format(conversion=conversie, swing=schommeling),
	)

	ebitda_cagr, omzet_cagr = _getal(rij.get("Driver_EBITDA_CAGR_Pct")), _getal(rij.get("Driver_Historische_CAGR_Pct"))
	w = config.SCORE_TREND_GEWICHT_EBITDA
	voeg(
		"trend",
		w * lineair(ebitda_cagr, *config.SCORE_CAGR_PCT) + (1 - w) * lineair(omzet_cagr, *config.SCORE_CAGR_PCT),
		labels.SCORE_REASON_TREND.format(ebitda=ebitda_cagr, revenue=omzet_cagr),
	)

	# The margin on gross margin for every company (audit A4); the margin on revenue is information
	ebitda, marge = _getal(rij.get("Genormaliseerde_EBITDA")), _getal(rij.get("Driver_EBITDA_Marge_Brutomarge_Pct"))
	op_omzet = _getal(rij.get("Driver_EBITDA_Marge_Pct"))
	omzet_tekst = (
		labels.SCORE_REVENUE_MARGIN.format(margin=op_omzet)
		if rij.get("Omzet_Basis") == labels.BASIS_REVENUE and not math.isnan(op_omzet)
		else labels.SCORE_REVENUE_NOT_PUBLISHED
	)
	voeg(
		"scale",
		(lineair(ebitda, *config.SCORE_EBITDA_EUR) + lineair(marge, *config.SCORE_EBITDA_MARGE_PCT)) / 2,
		labels.SCORE_REASON_SCALE.format(ebitda=0.0 if math.isnan(ebitda) else ebitda / 1e6, margin=marge, revenue=omzet_tekst),
	)

	hoog, middel = int(rij.get("Aantal_Hoge_Vlaggen", 0)), int(rij.get("Aantal_Middel_Vlaggen", 0))
	governance = 0.0 if hoog >= 2 else max(0.0, 100.0 - config.SCORE_STRAF_HOGE_VLAG * hoog - config.SCORE_STRAF_MIDDEL_VLAG * middel)
	voeg("governance", governance, labels.SCORE_REASON_GOVERNANCE.format(high=hoog, medium=middel))

	volledigheid = str(rij.get("Data_Volledigheid", ""))
	geverifieerd, controleerbaar = _citaat_aandeel(rij)
	if rij.get("Check_Data") != labels.CHECK_OK or volledigheid.startswith(labels.DATA_INSUFFICIENT):
		data, reden = 0.0, volledigheid
	elif volledigheid != labels.DATA_COMPLETE:
		data, reden = float(config.SCORE_DATA_GEDEELTELIJK), volledigheid
	elif controleerbaar:
		data = config.SCORE_DATA_VOLLEDIG + (100 - config.SCORE_DATA_VOLLEDIG) * geverifieerd / controleerbaar
		reden = labels.SCORE_REASON_DATA.format(verified=geverifieerd, total=controleerbaar)
	else:
		data, reden = float(config.SCORE_DATA_GEEN_CITATEN), labels.SCORE_REASON_DATA_NO_QUOTES
	voeg("data", data, reden)
	return uit


def totaal(lijst):
	return sum(component["gewicht"] * component["score"] for component in lijst)


def zwakste(lijst, aantal=2):
	return sorted(lijst, key=lambda component: component["score"])[:aantal]


def toelichting(lijst):
	return "; ".join(f"{c['label']} {c['score']:.0f}/100 ({c['reden']})" for c in lijst)


def _met_daling(rij, daling_pct):
	"""The row with Screening Base EBITDA (1 - daling_pct / 100) x as high in every year; price and debt stay sized on the reported EBITDA."""
	nieuw = dict(rij)
	nieuw["LBO_Assumpties"] = {
		**rij["LBO_Assumpties"],
		"screening_base": assumpties.verschuif_ebitda(
			rij["LBO_Assumpties"]["screening_base"],
			float(rij["Omzet_of_Brutomarge"]),
			float(rij["Personeelskosten"]),
			-daling_pct / 100,
		),
	}
	return nieuw


def covenant_buffer(rij, senior_multiple=None):
	"""{pct, bindend}: the largest lasting EBITDA decline (%) that Screening Base absorbs at market leverage.

	Every covenant met every year, cash never below the minimum and the RCF repaid at exit
	(structurering.haalt_covenants, the same tests as the debt capacity). Bisection from 0% to
	config.BUFFER_MAX_PCT to config.BUFFER_PRECISIE_PP. bindend: the first test that breaks just
	above the buffer, as 'DSCR Y2'. senior_multiple: another senior multiple than the market (tests).
	Without debt capacity or EBITDA: 0 and no binding test.
	"""
	leeg = {"pct": 0.0, "bindend": ""}
	capaciteit = _getal(rij.get("Debt_Capacity_Multiple"))
	ebitda = _getal(rij.get("Genormaliseerde_EBITDA"))
	if math.isnan(capaciteit) or math.isnan(ebitda) or ebitda <= 0 or "screening_base" not in rij["LBO_Assumpties"]:
		return leeg
	markt = standaard_structuur(ebitda)
	senior = markt.senior_multiple if senior_multiple is None else senior_multiple
	structuur = replace(
		markt, senior_multiple=min(senior, structurering.max_senior_voor_equity(markt.entry_multiple, markt.vendor_pct))
	)
	minimum_cash = _getal(rij.get("Minimum_Operationele_Cash"))

	def toets(daling_pct):
		model = bereken_lbo(_met_daling(rij, daling_pct), "screening_base", structuur)
		return structurering.haalt_covenants(model), model

	ok, model = toets(0.0)
	if math.isnan(_getal(model["LBO_Instap_EV"])):
		return leeg
	if not ok:
		return {"pct": 0.0, "bindend": structurering.eerste_breuk(model, minimum_cash)}
	ok, model = toets(config.BUFFER_MAX_PCT)
	if ok:
		return {"pct": float(config.BUFFER_MAX_PCT), "bindend": labels.BINDING_BUFFER_CAP.format(pct=config.BUFFER_MAX_PCT)}
	onder, boven, falend = 0.0, float(config.BUFFER_MAX_PCT), model
	for _ in range(config.LBO_BISECTIE_MAX_ITERATIES):
		if boven - onder <= config.BUFFER_PRECISIE_PP:
			break
		midden = (onder + boven) / 2
		ok, model = toets(midden)
		if ok:
			onder = midden
		else:
			boven, falend = midden, model
	return {"pct": onder, "bindend": structurering.eerste_breuk(falend, minimum_cash)}


def analyseer(rij):
	lijst = componenten(rij)
	buffer = covenant_buffer(rij)
	return {
		"Score": totaal(lijst),
		"Score_Componenten": lijst,
		"Score_Toelichting": toelichting(lijst),
		"Covenant_Buffer_Pct": buffer["pct"],
		"Covenant_Buffer_Bindend": buffer["bindend"],
	}
