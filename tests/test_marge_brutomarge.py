"""Audit A4: Scale & Margin scores the EBITDA margin on gross margin for every company.

Before, a full schema was scored on EBITDA / revenue and an abbreviated schema on EBITDA / gross margin:
two different measures. A reseller or processor with a thin margin on revenue but a healthy margin on
gross margin scored far too low. The margin on revenue stays in the output as information.
"""
from dataclasses import replace

import pytest

from src import config, labels, scorecard
from src.calculations import bouw_dataframe
from src.nbb_csv import bouw_cijfers
from tests.conftest import TEKSTVELDEN, neerlegging


def schaal(rij):
	return next(c for c in rij["Score_Componenten"] if c["sleutel"] == "scale")


def test_the_margin_band_is_on_gross_margin():
	assert config.SCORE_EBITDA_MARGE_PCT == (10.0, 40.0)


def test_gross_margin_driver_is_the_lower_of_average_and_last_year(filings):
	"""Testco: EBITDA / (revenue - purchases) = 1.4/3.6, 1.5/3.8, 1.6/4.0."""
	marges = [1.4 / 3.6, 1.5 / 3.8, 1.6 / 4.0]
	verwacht = min(sum(marges) / 3, marges[-1]) * 100
	assert bouw_cijfers(filings)["Driver_EBITDA_Marge_Brutomarge_Pct"] == pytest.approx(verwacht)


def test_full_and_abbreviated_schema_now_score_the_same_margin(filings, filings_vkt):
	"""The same company filed in a full and an abbreviated schema gets the same margin score."""
	vol = bouw_dataframe([{**bouw_cijfers(filings), **TEKSTVELDEN}]).iloc[0]
	vkt = bouw_dataframe([{**bouw_cijfers(filings_vkt), **TEKSTVELDEN}]).iloc[0]
	assert vol["Schema_Type"] == "VOL" and vkt["Schema_Type"] != "VOL"
	assert vol["Driver_EBITDA_Marge_Brutomarge_Pct"] == pytest.approx(vkt["Driver_EBITDA_Marge_Brutomarge_Pct"])
	assert schaal(vol)["score"] == pytest.approx(schaal(vkt)["score"])
	# The revenue margin differs (16% on revenue against 40% on gross margin) and is information only
	assert vol["Driver_EBITDA_Marge_Pct"] < vkt["Driver_EBITDA_Marge_Pct"]


def test_scale_scores_ebitda_and_the_gross_margin(cijfers):
	rij = bouw_dataframe([cijfers]).iloc[0]
	verwacht = (
		scorecard.lineair(rij["Genormaliseerde_EBITDA"], *config.SCORE_EBITDA_EUR)
		+ scorecard.lineair(rij["Driver_EBITDA_Marge_Brutomarge_Pct"], *config.SCORE_EBITDA_MARGE_PCT)
	) / 2
	assert schaal(rij)["score"] == pytest.approx(verwacht)


def test_reason_names_both_margins(filings, filings_vkt):
	vol = bouw_dataframe([{**bouw_cijfers(filings), **TEKSTVELDEN}]).iloc[0]
	vkt = bouw_dataframe([{**bouw_cijfers(filings_vkt), **TEKSTVELDEN}]).iloc[0]
	assert "of gross margin" in schaal(vol)["reden"] and "of revenue" in schaal(vol)["reden"]
	assert labels.SCORE_REVENUE_NOT_PUBLISHED in schaal(vkt)["reden"]


def handelaar(filing):
	"""A reseller: the same gross margin and costs as Testco, but 3x the revenue and purchases."""
	codes = dict(filing.codes)
	extra = codes["70"] * 2
	for code in ("70", "70/76A", "60", "60/66A"):
		codes[code] += extra
	return replace(filing, codes=codes)


def test_a_reseller_is_no_longer_punished_for_its_revenue(filings):
	"""Same gross margin and EBITDA: the margin score no longer depends on how much is resold."""
	gewoon = bouw_dataframe([{**bouw_cijfers(filings), **TEKSTVELDEN}]).iloc[0]
	reseller = bouw_dataframe([{**bouw_cijfers([handelaar(f) for f in filings]), **TEKSTVELDEN}]).iloc[0]
	assert reseller["Check_Data"] == labels.CHECK_OK
	assert reseller["Driver_EBITDA_Marge_Pct"] < gewoon["Driver_EBITDA_Marge_Pct"] / 2  # thin on revenue
	assert reseller["Driver_EBITDA_Marge_Brutomarge_Pct"] == pytest.approx(gewoon["Driver_EBITDA_Marge_Brutomarge_Pct"])
	assert schaal(reseller)["score"] == pytest.approx(schaal(gewoon)["score"])


def test_no_gross_margin_scores_zero_on_margin(cijfers):
	rij = bouw_dataframe([{**cijfers, "Driver_EBITDA_Marge_Brutomarge_Pct": float("nan")}]).iloc[0]
	assert schaal(rij)["score"] == pytest.approx(scorecard.lineair(rij["Genormaliseerde_EBITDA"], *config.SCORE_EBITDA_EUR) / 2)
