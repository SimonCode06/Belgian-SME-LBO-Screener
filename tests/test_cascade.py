"""Phase 5.5: the new cascade in bepaal_status, one test per step."""
import pandas as pd
import pytest

from src import config, labels
from src.calculations import bepaal_status, bouw_dataframe


def componenten(score):
	return [
		{"sleutel": s, "label": labels.SCORE_LABELS[s], "gewicht": g, "score": score, "reden": "x"}
		for s, g in config.SCORE_GEWICHTEN.items()
	]


def rij(**wijzig):
	"""A row that passes every gate, with a strong score: change one field per test."""
	basis = {
		"Check_Data": labels.CHECK_OK,
		"LBO_Balanscheck": labels.CHECK_OK,
		"Data_Volledigheid": labels.DATA_COMPLETE,
		"Driver_Aantal_Jaren": 3,
		"Genormaliseerde_EBITDA": 1_500_000.0,
		"Debt_Capacity_Status": labels.CAPACITY_OK,
		"Debt_Capacity_Multiple": 2.5,
		"ATP_Max_Equity_Price": 8_000_000.0,
		"Score": 80.0,
		"Covenant_Buffer_Pct": 30.0,
		"Covenant_Buffer_Bindend": "DSCR Y2",
		"Aantal_Hoge_Vlaggen": 0,
		"Dealtype": labels.DEAL_PRIMARY,
		"Score_Componenten": componenten(80.0),
	}
	basis.update(wijzig)
	return pd.Series(basis)


def test_strong():
	assert bepaal_status(rij()) == labels.STATUS_STRONG


def test_1_data_does_not_reconcile():
	assert bepaal_status(rij(Check_Data=labels.check_review(["x"]))) == labels.STATUS_REVIEW_DATA


def test_2_model_does_not_reconcile():
	assert bepaal_status(rij(LBO_Balanscheck=labels.CHECK_ERROR)) == labels.STATUS_REVIEW_MODEL


@pytest.mark.parametrize("wijzig", [{"Data_Volledigheid": labels.data_insufficient("62")}, {"Driver_Aantal_Jaren": 2}])
def test_3_insufficient_data_and_too_few_years(wijzig):
	assert bepaal_status(rij(**wijzig)) == labels.STATUS_INSUFFICIENT


def test_4_no_ebitda_and_too_small():
	assert bepaal_status(rij(Genormaliseerde_EBITDA=-1.0)) == labels.STATUS_NO_GO_EBITDA
	assert bepaal_status(rij(Genormaliseerde_EBITDA=float("nan"))) == labels.STATUS_NO_GO_EBITDA
	assert bepaal_status(rij(Genormaliseerde_EBITDA=config.LBO_MIN_EBITDA - 1)) == labels.STATUS_NO_GO_SIZE


def test_5_no_debt_capacity():
	assert bepaal_status(rij(Debt_Capacity_Multiple=config.LBO_MIN_DEBT_CAPACITY - 0.01)) == labels.STATUS_NO_GO_CAPACITY
	assert bepaal_status(rij(Debt_Capacity_Status=labels.CAPACITY_NONE, Debt_Capacity_Multiple=0.0)) == labels.STATUS_NO_GO_CAPACITY


def test_6_no_equity_for_the_seller():
	assert bepaal_status(rij(ATP_Max_Equity_Price=-1.0)) == labels.STATUS_NO_GO_EQUITY
	assert bepaal_status(rij(ATP_Max_Equity_Price=float("nan"))) == labels.STATUS_NO_GO_EQUITY


@pytest.mark.parametrize(
	"wijzig, reden",
	[
		({"Dealtype": labels.DEAL_CARVE_OUT}, "Carve-out deal"),
		({"Dealtype": labels.DEAL_SECONDARY}, "Secondary deal"),
		({"Aantal_Hoge_Vlaggen": 1}, "1 high red flag"),
		({"Covenant_Buffer_Pct": 10.0, "Covenant_Buffer_Bindend": "DSCR Y1"}, "covenant buffer 10% (DSCR Y1)"),
	],
)
def test_7_strong_score_but_a_blocker_gives_possible_with_the_reason(wijzig, reden):
	status = bepaal_status(rij(**wijzig))
	assert status.startswith(labels.STATUS_POSSIBLE) and reden in status


def test_strong_at_exactly_the_buffer_threshold():
	assert bepaal_status(rij(Covenant_Buffer_Pct=float(config.BUFFER_STERK_PCT))) == labels.STATUS_STRONG
	assert bepaal_status(rij(Covenant_Buffer_Pct=config.BUFFER_STERK_PCT - 0.1)).startswith(labels.STATUS_POSSIBLE)


def test_price_is_no_condition_for_strong():
	"""The price only counts in the score (Price Headroom): a negative headroom does not block STRONG by itself."""
	assert bepaal_status(rij(ATP_Headroom_Pct=-25.0)) == labels.STATUS_STRONG


def test_a_low_buffer_is_named_whatever_the_score():
	status = bepaal_status(rij(Score=60.0, Covenant_Buffer_Pct=5.0, Covenant_Buffer_Bindend="Leverage Y1", Score_Componenten=componenten(60.0)))
	assert status.startswith(labels.STATUS_POSSIBLE) and "covenant buffer 5% (Leverage Y1)" in status
	weak = bepaal_status(rij(Score=40.0, Covenant_Buffer_Pct=0.0, Covenant_Buffer_Bindend="DSCR Y1", Score_Componenten=componenten(40.0)))
	assert weak.startswith(labels.STATUS_WEAK) and "covenant buffer 0% (DSCR Y1)" in weak
	# a buffer above the threshold is no reason
	assert "covenant buffer" not in bepaal_status(rij(Score=60.0, Score_Componenten=componenten(60.0)))


def test_8_possible_names_the_two_weakest_components():
	lijst = componenten(60.0)
	lijst[0]["score"], lijst[3]["score"] = 10.0, 20.0
	status = bepaal_status(rij(Score=60.0, Score_Componenten=lijst))
	assert status.startswith(labels.STATUS_POSSIBLE)
	assert "Debt Capacity 10" in status and "Trend 20" in status


def test_9_weak_below_the_possible_threshold():
	status = bepaal_status(rij(Score=config.SCORE_MOGELIJK - 1, Score_Componenten=componenten(30.0)))
	assert status.startswith(labels.STATUS_WEAK)


def test_the_analyst_case_is_shown_but_never_decides(cijfers):
	rij_df = bouw_dataframe([cijfers]).iloc[0]
	assert rij_df["Analyst_Case"].startswith("Analyst case (")
	assert "IRR" in rij_df["Analyst_Case"]
