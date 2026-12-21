"""A6, option B: a unitranche is tested on leverage only, as direct lenders do (audit B4).

Bank debt and TLA/TLB keep the bank covenant set (DSCR, interest cover, leverage). For a unitranche
the DSCR and the interest cover are information, not a test. Minimum cash and repaying the RCF stay
conditions for the debt capacity and the covenant buffer in every case.
"""
import pytest

from src import config, labels, structurering
from src.calculations import bouw_dataframe
from src.excel_model import bouw_werkboek
from src.lbo_model import covenant_drempels, senior_markt
from src.nbb_csv import bouw_meerjaren

UNITRANCHE = [(float("inf"), "Unitranche", 0.01, 0.08, config.COVENANTS_ALLEEN_LEVERAGE)]
UNITRANCHE_BANKTESTEN = [(float("inf"), "Unitranche", 0.01, 0.08, config.COVENANTS_BANK)]


def test_every_market_band_names_its_covenant_set():
	sets = {naam: covenants for _, naam, _, _, covenants in config.LBO_SENIOR_MARKT}
	assert config.COVENANTS_BANK == ("dscr", "icr", "leverage")
	assert config.COVENANTS_ALLEEN_LEVERAGE == ("leverage",)
	unitranche = [naam for naam in sets if naam.startswith("Unitranche")]
	assert len(unitranche) == 1 and sets[unitranche[0]] == config.COVENANTS_ALLEEN_LEVERAGE
	assert "Leverage Covenant Only" in unitranche[0]  # visible wherever the senior type is shown
	assert all(covenants == config.COVENANTS_BANK for naam, covenants in sets.items() if naam not in unitranche)


@pytest.mark.parametrize(
	"ebitda, dscr, icr",
	[(1_000_000, 1.20, 3.0), (5_000_000, 1.20, 3.0), (11_500_000, None, None)],
)
def test_covenant_thresholds_follow_the_deal_size(ebitda, dscr, icr):
	assert covenant_drempels(ebitda) == {"dscr": dscr, "icr": icr, "leverage": config.LBO_COVENANT_MAX_LEVERAGE}
	assert senior_markt(ebitda)[0].startswith("Unitranche") == (dscr is None)


def test_a_unitranche_is_never_bound_by_dscr_or_interest_cover(cijfers, monkeypatch):
	monkeypatch.setattr(config, "LBO_SENIOR_MARKT", UNITRANCHE)
	rij = bouw_dataframe([cijfers]).iloc[0]
	assert not rij["Debt_Capacity_Bindend"].startswith(("DSCR", "Interest"))
	assert not rij["Covenant_Buffer_Bindend"].startswith(("DSCR", "Interest"))
	for model in rij["LBO_Scenarios"].values():
		assert model["Covenant_Drempels"]["dscr"] is None
		assert "DSCR" not in model["LBO_Convenanten"] and "Interest" not in model["LBO_Convenanten"]


def test_leverage_only_carries_more_debt_than_the_bank_set(cijfers, monkeypatch):
	monkeypatch.setattr(config, "LBO_SENIOR_MARKT", UNITRANCHE_BANKTESTEN)
	met_banktesten = bouw_dataframe([cijfers]).iloc[0]
	monkeypatch.setattr(config, "LBO_SENIOR_MARKT", UNITRANCHE)
	alleen_leverage = bouw_dataframe([cijfers]).iloc[0]
	assert met_banktesten["Debt_Capacity_Bindend"].startswith(("DSCR", "Interest"))
	assert alleen_leverage["Debt_Capacity_Multiple"] > met_banktesten["Debt_Capacity_Multiple"]
	assert alleen_leverage["Covenant_Buffer_Pct"] >= met_banktesten["Covenant_Buffer_Pct"]


def test_leverage_and_cash_still_bind_a_unitranche(cijfers, monkeypatch):
	"""The leverage covenant, minimum cash and the RCF stay: too much debt still fails."""
	monkeypatch.setattr(config, "LBO_SENIOR_MARKT", UNITRANCHE)
	rij = bouw_dataframe([cijfers]).iloc[0]
	model = structurering.bereken_lbo(
		rij, "screening_stress",
		structurering.Structuur(rij["Instap_Multiple"], rij["Instap_Multiple"], config.LBO_MAX_SENIOR_MULTIPLE + 1.0, config.LBO_VENDOR_LOAN_PCT_EV),
	)
	assert not structurering.haalt_covenants(model)
	assert structurering.eerste_breuk(model, rij["Minimum_Operationele_Cash"]).startswith(("Leverage", "Minimum Cash", "RCF", "EBITDA"))


def test_bank_debt_keeps_the_bank_covenants(cijfers):
	rij = bouw_dataframe([cijfers]).iloc[0]  # Testco: EUR 1.6 mln EBITDA, a bank loan
	assert rij["Debt_Capacity_Bindend"] == "DSCR Y1"
	assert rij["LBO_Scenarios"]["screening_base"]["Covenant_Drempels"] == {
		"dscr": config.LBO_COVENANT_MIN_DSCR, "icr": config.LBO_COVENANT_MIN_RENTEDEKKING, "leverage": config.LBO_COVENANT_MAX_LEVERAGE,
	}


def _naam_waarde(wb, naam):
	bestemming = next(iter(wb.defined_names[naam].destinations))
	return wb[bestemming[0]][bestemming[1].replace("$", "")].value


def test_workbook_leaves_the_untested_covenants_blank(cijfers, filings, monkeypatch):
	"""The yellow input cells stay: blank means 'not tested'; typing 1.20 switches the DSCR test back on live."""
	jaren = [jaar["Model"] for jaar in bouw_meerjaren(filings)]
	bank, _ = bouw_werkboek(bouw_dataframe([cijfers]).iloc[0], jaren)
	monkeypatch.setattr(config, "LBO_SENIOR_MARKT", UNITRANCHE)
	unitranche, _ = bouw_werkboek(bouw_dataframe([cijfers]).iloc[0], jaren)
	assert _naam_waarde(bank, "Min_DSCR") == config.LBO_COVENANT_MIN_DSCR
	assert _naam_waarde(bank, "Min_ICR") == config.LBO_COVENANT_MIN_RENTEDEKKING
	assert _naam_waarde(unitranche, "Min_DSCR") is None and _naam_waarde(unitranche, "Min_ICR") is None
	assert _naam_waarde(unitranche, "Max_Leverage") == config.LBO_COVENANT_MAX_LEVERAGE
	formules = [cel.value for regel in unitranche[labels.TAB_LBO].iter_rows() for cel in regel if isinstance(cel.value, str)]
	assert any("ISBLANK(Min_DSCR)" in formule for formule in formules)
	assert any("ISBLANK(Min_ICR)" in formule for formule in formules)
