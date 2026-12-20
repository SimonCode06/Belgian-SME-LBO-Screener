"""Phase 5.3-5.4: scorecard and covenant buffer (audit A3)."""
import copy
from dataclasses import replace

import pytest

from src import assumpties, config, labels, scorecard, structurering
from src.calculations import bouw_dataframe
from src.lbo_model import bereken_lbo, kies_multiples, standaard_structuur
from src.nbb_csv import bouw_cijfers
from tests.conftest import TEKSTVELDEN, neerlegging
from tests.test_screening import ai_rij
from tests.test_assumpties import nagebootste_gemini_respons


@pytest.fixture
def rij(cijfers):
	return bouw_dataframe([cijfers]).iloc[0]


def test_linear_scoring_and_bounds():
	assert scorecard.lineair(0.5, 0.5, 3.0) == 0.0
	assert scorecard.lineair(3.0, 0.5, 3.0) == 100.0
	assert scorecard.lineair(1.75, 0.5, 3.0) == pytest.approx(50.0)
	assert scorecard.lineair(10.0, 0.5, 3.0) == 100.0 and scorecard.lineair(-1.0, 0.5, 3.0) == 0.0
	assert scorecard.lineair(3.0, 5.0, 1.0) == pytest.approx(50.0)  # lower is better
	assert scorecard.lineair(float("nan"), 0, 1) == 0.0


def test_weights_add_up_to_one():
	assert sum(config.SCORE_GEWICHTEN.values()) == pytest.approx(1.0)


def test_score_has_seven_explained_components(rij):
	lijst = rij["Score_Componenten"]
	assert [c["sleutel"] for c in lijst] == list(config.SCORE_GEWICHTEN)
	assert all(0 <= c["score"] <= 100 and c["reden"] for c in lijst)
	assert rij["Score"] == pytest.approx(sum(c["gewicht"] * c["score"] for c in lijst))
	assert labels.SCORE_LABELS["debt_capacity"] in rij["Score_Toelichting"]


def test_governance_component_counts_high_and_medium_flags(cijfers):
	een_hoge = bouw_dataframe([{**cijfers, "Eigen_Vermogen": -1.0}]).iloc[0]
	twee_hoge = bouw_dataframe([{**cijfers, "Eigen_Vermogen": -1.0, "Commissaris_Oordeel": labels.OPINION_ADVERSE}]).iloc[0]

	def gov(r):
		return next(c["score"] for c in r["Score_Componenten"] if c["sleutel"] == "governance")

	middel = een_hoge["Aantal_Middel_Vlaggen"]
	assert gov(een_hoge) == pytest.approx(max(0, 100 - 40 - 15 * middel))
	assert gov(twee_hoge) == 0.0


def test_score_and_buffer_do_not_move_with_a_new_ai_snapshot(cijfers, filings):
	ander = copy.deepcopy(nagebootste_gemini_respons())
	for regel in ander["regels"]:
		regel["waarden"] = [waarde * 1.4 for waarde in regel["waarden"]]
	a = bouw_dataframe([ai_rij(cijfers, filings)]).iloc[0]
	b = bouw_dataframe([ai_rij(cijfers, filings, ander)]).iloc[0]
	assert a["LBO_IRR_Exact_Pct"] != b["LBO_IRR_Exact_Pct"]  # the analyst case does move
	assert a["Score"] == pytest.approx(b["Score"])
	assert a["Covenant_Buffer_Pct"] == b["Covenant_Buffer_Pct"]
	assert a["LBO_Status"] == b["LBO_Status"]  # no label tilts on a new AI snapshot alone


# --- Covenant buffer (audit A3): credit at market leverage, not price ---

def kas_sterk(filing, dso=0.02, dpo=0.35):
	"""The same filing for a company paid fast and paying slowly (negative working capital); every total still reconciles."""
	codes = dict(filing.codes)
	minder_vorderingen = codes["40"] - codes["70"] * dso
	meer_schulden = codes["60"] * dpo - codes["44"]
	codes.update({"40": codes["70"] * dso, "40/41": codes["70"] * dso, "44": codes["60"] * dpo})
	for code in ("42/48", "17/49", "29/58", "20/58", "10/49"):
		codes[code] += meer_schulden
	codes["54/58"] += minder_vorderingen + meer_schulden
	return replace(filing, codes=codes)


def _buffer_model(rij, daling_pct, senior_multiple=None):
	"""Screening Base with a lasting EBITDA decline, at the market structure (senior capped by the sponsor equity)."""
	basis = standaard_structuur(float(rij["Genormaliseerde_EBITDA"]))
	senior = basis.senior_multiple if senior_multiple is None else senior_multiple
	structuur = replace(basis, senior_multiple=min(senior, structurering.max_senior_voor_equity(basis.entry_multiple, basis.vendor_pct)))
	variant = dict(rij)
	variant["LBO_Assumpties"] = {
		**rij["LBO_Assumpties"],
		"screening_base": assumpties.verschuif_ebitda(
			rij["LBO_Assumpties"]["screening_base"], float(rij["Omzet_of_Brutomarge"]), float(rij["Personeelskosten"]), -daling_pct / 100
		),
	}
	return bereken_lbo(variant, "screening_base", structuur)


def test_buffer_is_the_largest_lasting_decline_that_meets_every_covenant(rij):
	"""Found by bisection to 1 pp: the buffer passes, 1 pp more fails."""
	buffer = rij["Covenant_Buffer_Pct"]
	assert 0 < buffer < config.BUFFER_MAX_PCT
	assert structurering.haalt_covenants(_buffer_model(rij, buffer))
	assert not structurering.haalt_covenants(_buffer_model(rij, buffer + config.BUFFER_PRECISIE_PP))


def test_buffer_is_measured_at_market_leverage_not_at_debt_capacity(rij):
	"""Testco's debt capacity (stress) is just below the market senior multiple: the buffer is not the ~20% stress by construction."""
	_, markt = kies_multiples(rij["Genormaliseerde_EBITDA"])
	assert rij["Debt_Capacity_Multiple"] < markt
	assert rij["Covenant_Buffer_Pct"] == pytest.approx(scorecard.covenant_buffer(rij, senior_multiple=markt)["pct"])
	assert rij["Covenant_Buffer_Pct"] < scorecard.covenant_buffer(rij, senior_multiple=rij["Debt_Capacity_Multiple"])["pct"]


def test_capacity_well_above_market_debt_gives_a_higher_buffer(filings):
	"""Same EBITDA, so the same market debt; the company with negative working capital carries far more debt."""
	net_onder = bouw_dataframe([{**bouw_cijfers(filings), **TEKSTVELDEN}]).iloc[0]
	sterk_filings = [kas_sterk(f) for f in filings_met_afschrijving(500_000.0)]
	ruim_boven = bouw_dataframe([{**bouw_cijfers(sterk_filings), **TEKSTVELDEN}]).iloc[0]
	_, markt = kies_multiples(net_onder["Genormaliseerde_EBITDA"])
	assert ruim_boven["Genormaliseerde_EBITDA"] == pytest.approx(net_onder["Genormaliseerde_EBITDA"])
	assert ruim_boven["Check_Data"] == labels.CHECK_OK
	assert net_onder["Debt_Capacity_Multiple"] < markt < ruim_boven["Debt_Capacity_Multiple"] - 0.25
	assert ruim_boven["Covenant_Buffer_Pct"] > net_onder["Covenant_Buffer_Pct"] + 10


def filings_met_afschrijving(afschrijving):
	return [
		neerlegging(2022, 9_000_000.0, 5_400_000.0, 2_000_000.0, afschrijving=afschrijving),
		neerlegging(2023, 9_500_000.0, 5_700_000.0, 2_100_000.0, afschrijving=afschrijving),
		neerlegging(2024, 10_000_000.0, 6_000_000.0, 2_200_000.0, afschrijving=afschrijving),
	]


def test_more_senior_debt_never_gives_a_higher_buffer(rij):
	vorige = float("inf")
	for senior in (0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0):
		buffer = scorecard.covenant_buffer(rij, senior_multiple=senior)["pct"]
		assert buffer <= vorige
		vorige = buffer


def test_buffer_is_zero_with_the_binding_test_when_the_covenants_already_fail(rij):
	uit = scorecard.covenant_buffer(rij, senior_multiple=4.0)
	assert not structurering.haalt_covenants(_buffer_model(rij, 0.0, senior_multiple=4.0))
	assert uit["pct"] == 0.0
	assert uit["bindend"].startswith("DSCR Y")


def test_buffer_is_capped_at_60_without_debt(rij):
	uit = scorecard.covenant_buffer(rij, senior_multiple=0.0)
	assert uit["pct"] == config.BUFFER_MAX_PCT == 60
	assert uit["bindend"] == labels.BINDING_BUFFER_CAP.format(pct=config.BUFFER_MAX_PCT)


def test_binding_covenant_is_filled_in(rij):
	assert rij["Covenant_Buffer_Bindend"] == structurering.eerste_breuk(
		_buffer_model(rij, rij["Covenant_Buffer_Pct"] + config.BUFFER_PRECISIE_PP), rij["Minimum_Operationele_Cash"]
	)
	assert rij["Covenant_Buffer_Bindend"].startswith(("DSCR", "Interest", "Leverage", "Minimum Cash", "RCF", "EBITDA"))


def test_without_ebitda_the_buffer_is_zero(cijfers):
	rij = bouw_dataframe([{**cijfers, "Bedrijfswinst_EBIT": -2_000_000.0}]).iloc[0]
	assert rij["Covenant_Buffer_Pct"] == 0.0 and rij["Covenant_Buffer_Bindend"] == ""
	assert "Robuustheid_Pct" not in rij and "Robuustheid_Runs" not in rij


def test_the_robustness_grid_settings_are_gone():
	for naam in ("ROBUUST_EBITDA", "ROBUUST_MULTIPLE", "ROBUUST_SENIOR_KORTING", "ROBUUST_STERK_PCT"):
		assert not hasattr(config, naam)
	assert (config.BUFFER_STERK_PCT, config.BUFFER_MAX_PCT, config.BUFFER_PRECISIE_PP) == (25, 60, 1.0)
