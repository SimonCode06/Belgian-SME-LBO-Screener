"""A6, two input flaws in the rule-based drivers (F and G), fixed before the calibration.

F. The capex driver was the plain average of the yearly capex/revenue ratios. A fast grower then gets
   too much capex: its early years, with little revenue, weigh as much as the last. Now it is the
   weighted ratio: total capex / total revenue over the same years.
G. The screening case lets personnel grow with 75% of the volume (operating leverage). For a company
   whose personnel is the product (staffing: personnel >= 75% of revenue), that turns a thin margin
   into a growth story. Those companies get an elasticity of 1.0: no operating leverage.
"""
from dataclasses import replace

import pytest

from src import config
from src.calculations import bouw_dataframe
from src.nbb_csv import bouw_cijfers
from tests.conftest import TEKSTVELDEN, neerlegging


def met_capex(filing, capex):
	return replace(filing, codes={**filing.codes, "8169": capex})


# --- F. Capex driver ---------------------------------------------------------------------------

def test_constant_capex_ratio_is_unchanged():
	filings = [
		met_capex(neerlegging(2022, 8_000_000.0, 4_800_000.0, 1_800_000.0), 160_000.0),
		met_capex(neerlegging(2023, 9_000_000.0, 5_400_000.0, 2_000_000.0), 180_000.0),
		met_capex(neerlegging(2024, 10_000_000.0, 6_000_000.0, 2_200_000.0), 200_000.0),
	]
	assert bouw_cijfers(filings)["Driver_Capex_Pct"] == pytest.approx(2.0)


def test_a_fast_grower_gets_the_weighted_capex_ratio():
	"""Revenue 2, 4, 8 mln with capex 300k, 200k, 200k: average of the ratios 8.75%, weighted 700/14,000 = 5%."""
	filings = [
		met_capex(neerlegging(2022, 2_000_000.0, 1_200_000.0, 400_000.0, overige=100_000.0), 300_000.0),
		met_capex(neerlegging(2023, 4_000_000.0, 2_400_000.0, 800_000.0, overige=150_000.0), 200_000.0),
		met_capex(neerlegging(2024, 8_000_000.0, 4_800_000.0, 1_600_000.0, overige=200_000.0), 200_000.0),
	]
	cijfers = bouw_cijfers(filings)
	assert cijfers["Driver_Capex_Pct"] == pytest.approx(700_000 / 14_000_000 * 100)
	assert cijfers["Driver_Capex_Pct"] < (15.0 + 5.0 + 2.5) / 3  # the old, plain average


def test_a_year_without_known_capex_leaves_out_both_capex_and_revenue():
	filings = [
		met_capex(neerlegging(2022, 2_000_000.0, 1_200_000.0, 400_000.0, overige=100_000.0), 300_000.0),
		met_capex(neerlegging(2023, 4_000_000.0, 2_400_000.0, 800_000.0, overige=150_000.0), 200_000.0),
		met_capex(neerlegging(2024, 8_000_000.0, 4_800_000.0, 1_600_000.0, overige=200_000.0), 200_000.0),
	]
	# Year 1 has fixed assets but no statement of acquisitions: its capex is unknown (NaN), not 0
	codes = {code: bedrag for code, bedrag in filings[0].codes.items() if not code.startswith("81")}
	filings[0] = replace(filings[0], codes=codes)
	assert bouw_cijfers(filings)["Driver_Capex_Pct"] == pytest.approx(400_000 / 12_000_000 * 100)


# --- G. Operating leverage for personnel-intensive companies -----------------------------------

def personeelsbedrijf(aandeel):
	"""A staffing-like company: personnel is `aandeel` of revenue, purchases are small, a thin margin."""
	jaren = [(2022, 9_000_000.0), (2023, 9_500_000.0), (2024, 10_000_000.0)]
	return [
		neerlegging(jaar, omzet, omzet * 0.02, omzet * aandeel, overige=omzet * (0.96 - aandeel) - 100_000.0)
		for jaar, omzet in jaren
	]


def _elasticiteit(cijfers):
	rij = bouw_dataframe([{**cijfers, **TEKSTVELDEN}]).iloc[0]
	return rij["LBO_Assumpties"]["screening_base"]["vte_elasticiteit"]["waarden"], rij


def test_a_normal_company_keeps_operating_leverage(cijfers):
	waarden, _ = _elasticiteit(cijfers)
	assert waarden == [config.LBO_VTE_ELASTICITEIT] * 5 == [0.75] * 5


def test_personnel_intensive_company_gets_no_operating_leverage():
	waarden, rij = _elasticiteit(bouw_cijfers(personeelsbedrijf(0.86)))
	assert rij["Personeelskosten"] / rij["Omzet_of_Brutomarge"] == pytest.approx(0.86)
	assert waarden == [config.LBO_VTE_ELASTICITEIT_PERSONEELSINTENSIEF] * 5 == [1.0] * 5
	# The stress case follows the base case
	assert rij["LBO_Assumpties"]["screening_stress"]["vte_elasticiteit"]["waarden"] == [1.0] * 5


@pytest.mark.parametrize("aandeel, verwacht", [(0.74, 0.75), (0.75, 1.0)])
def test_the_threshold_is_personnel_at_75_percent_of_revenue(aandeel, verwacht):
	assert config.LBO_PERSONEELSINTENSIEF_PCT == 75.0
	waarden, _ = _elasticiteit(bouw_cijfers(personeelsbedrijf(aandeel)))
	assert waarden[0] == verwacht


def test_without_operating_leverage_a_thin_margin_does_not_turn_into_a_growth_story():
	"""Same company, elasticity 0.75 versus 1.0: with 0.75 the screening EBITDA in year 5 is far higher."""
	cijfers = bouw_cijfers(personeelsbedrijf(0.86))
	rij = bouw_dataframe([{**cijfers, **TEKSTVELDEN}]).iloc[0]
	oud = config.LBO_PERSONEELSINTENSIEF_PCT
	try:
		config.LBO_PERSONEELSINTENSIEF_PCT = 101.0  # switch the rule off
		met_hefboom = bouw_dataframe([{**cijfers, **TEKSTVELDEN}]).iloc[0]
	finally:
		config.LBO_PERSONEELSINTENSIEF_PCT = oud
	assert met_hefboom["LBO_Assumpties"]["screening_base"]["vte_elasticiteit"]["waarden"][0] == 0.75
	assert met_hefboom["ATP_Max_Entry_Multiple"] > rij["ATP_Max_Entry_Multiple"]
	jaar5 = rij["LBO_Scenarios"]["screening_base"]["LBO_EBITDA_Jaar5"]
	assert met_hefboom["LBO_Scenarios"]["screening_base"]["LBO_EBITDA_Jaar5"] > 1.2 * jaar5


def test_the_ai_case_keeps_its_own_elasticity():
	"""Only the rule-based drivers change: an AI snapshot keeps the elasticity Gemini proposed."""
	from tests.test_screening import ai_rij

	filings = personeelsbedrijf(0.86)
	rij = bouw_dataframe([ai_rij({**bouw_cijfers(filings), **TEKSTVELDEN}, filings)]).iloc[0]
	assert rij["LBO_Assumpties"]["screening_base"]["vte_elasticiteit"]["waarden"] == [1.0] * 5
	assert rij["LBO_Assumpties"]["base"]["vte_elasticiteit"]["waarden"] == [0.8] * 5  # the (mocked) Gemini value
