"""Audit A2: the deal type follows the ownership in the annual report, unless the analyst overrides it.

The override is deterministic (a JSON per company and fiscal year, like the adjustment ledger) and always
wins from the AI. A personal holding of natural persons is a primary buyout, not a carve-out.
"""
import json

import pytest

from src import config, dealtype, labels
from src.ai_extraction import bouw_oordeel_prompt
from src.calculations import bepaal_status, bouw_dataframe
from src.excel_model import bouw_werkboek
from src.nbb_csv import bouw_meerjaren
from src.tekst_schema import Eigendom
from tests.test_cascade import rij as cascade_rij


def eigendom(soort, moeder="GREEN HILL I bv"):
	return {
		"type": soort, "moederonderneming": moeder, "ondernemingsnummer_moeder": None, "consoliderend": "nee",
		"pagina": 3, "citaat": "x", "citaat_status": "geverifieerd",
	}


OVERRIDE = {"deal_type": labels.DEAL_PRIMARY, "reden": "GREEN HILL I bv is de holding van de oprichters"}

# Every figure that must stay identical when only the deal type changes
CIJFERS = (
	"Genormaliseerde_EBITDA", "Adjusted_Net_Debt", "Indicatieve_EV", "Debt_Capacity_Multiple", "Debt_Capacity_Bindend",
	"ATP_Max_Entry_Multiple", "ATP_Headroom_Pct", "ATP_Max_Equity_Price", "Score", "Score_Toelichting",
	"Covenant_Buffer_Pct", "Covenant_Buffer_Bindend", "LBO_IRR_Exact_Pct", "Aantal_Hoge_Vlaggen", "Aantal_Middel_Vlaggen",
)


# --- 2a. The analyst override ---------------------------------------------------------------

def test_override_path_follows_the_ledger_naming(tmp_path, monkeypatch):
	monkeypatch.setattr(config, "SNAPSHOT_FOLDER", tmp_path)
	pad = dealtype.override_pad("0123.456.789", "2024")
	assert pad == tmp_path / "0123456789_FY2024_dealtype.json"


def test_no_override_file_means_no_override(tmp_path):
	assert dealtype.laad_override(tmp_path / "ontbreekt.json") is None


def test_override_file_is_read(tmp_path):
	pad = tmp_path / "x_dealtype.json"
	pad.write_text(json.dumps(OVERRIDE), encoding="utf-8")
	assert dealtype.laad_override(pad) == OVERRIDE


@pytest.mark.parametrize(
	"inhoud, melding",
	[
		({"deal_type": "Primery", "reden": "x"}, "Primary, Carve-out, Secondary"),
		({"deal_type": "Unknown", "reden": "x"}, "Primary, Carve-out, Secondary"),
		({"deal_type": "Primary"}, "reden"),
		({"deal_type": "Primary", "reden": "  "}, "reden"),
		({"reden": "x"}, "deal_type"),
	],
)
def test_an_invalid_override_gives_a_clear_error(tmp_path, inhoud, melding):
	pad = tmp_path / "0123456789_FY2024_dealtype.json"
	pad.write_text(json.dumps(inhoud), encoding="utf-8")
	with pytest.raises(ValueError, match=melding) as fout:
		dealtype.laad_override(pad)
	assert pad.name in str(fout.value)


def test_a_broken_override_file_gives_a_clear_error(tmp_path):
	pad = tmp_path / "0123456789_FY2024_dealtype.json"
	pad.write_text("{niet: json", encoding="utf-8")
	with pytest.raises(ValueError, match=pad.name):
		dealtype.laad_override(pad)


def test_override_always_wins_from_the_ai():
	soort, toelichting = dealtype.bepaal(eigendom("groepsdochter"), OVERRIDE)
	assert soort == labels.DEAL_PRIMARY
	assert toelichting == f"Primary (analyst override: {OVERRIDE['reden']})"
	soort, _ = dealtype.bepaal(eigendom("zelfstandig"), {"deal_type": labels.DEAL_CARVE_OUT, "reden": "verkoop van een divisie"})
	assert soort == labels.DEAL_CARVE_OUT


def test_override_primary_on_a_carve_out_changes_nothing_but_the_deal_type(cijfers):
	carve_out = {**cijfers, "AI_Eigendom": eigendom("groepsdochter")}
	zonder = bouw_dataframe([carve_out]).iloc[0]
	met = bouw_dataframe([{**carve_out, "Dealtype_Override": OVERRIDE}]).iloc[0]
	assert zonder["Dealtype"] == labels.DEAL_CARVE_OUT and met["Dealtype"] == labels.DEAL_PRIMARY
	for veld in CIJFERS:
		assert met[veld] == zonder[veld] or (met[veld] != met[veld] and zonder[veld] != zonder[veld]), veld
	# The label only changes through the deal type condition
	assert "Carve-out deal; " in zonder["LBO_Status"]
	assert met["LBO_Status"] == zonder["LBO_Status"].replace("Carve-out deal; ", "")
	assert met["Dealtype_Override"] == OVERRIDE["reden"] and zonder["Dealtype_Override"] == ""
	assert met["Eigendom"] == zonder["Eigendom"]  # the AI reading stays visible next to the human decision


def test_override_can_make_a_carve_out_strong():
	"""In the cascade: the same strong row is POSSIBLE as a carve-out and STRONG once the analyst calls it Primary."""
	assert bepaal_status(cascade_rij(Dealtype=labels.DEAL_CARVE_OUT)).startswith(labels.STATUS_POSSIBLE)
	soort, _ = dealtype.bepaal(eigendom("groepsdochter"), OVERRIDE)
	assert bepaal_status(cascade_rij(Dealtype=soort)) == labels.STATUS_STRONG


def test_workbook_shows_that_a_human_decided(cijfers, filings):
	rij = bouw_dataframe([{**cijfers, "AI_Eigendom": eigendom("groepsdochter"), "Dealtype_Override": OVERRIDE}]).iloc[0]
	wb, _ = bouw_werkboek(rij, [jaar["Model"] for jaar in bouw_meerjaren(filings)])
	ws = wb[labels.TAB_SUMMARY]
	teksten = [cel.value for regel in ws.iter_rows() for cel in regel if isinstance(cel.value, str)]
	assert f"Deal type: Primary (analyst override: {OVERRIDE['reden']})" in teksten


def test_main_reads_the_override_next_to_the_ledger(tmp_path, monkeypatch):
	"""A run without an override file gets no override; a broken file is a run error, like the ledger."""
	import main as app

	monkeypatch.setattr(config, "SNAPSHOT_FOLDER", tmp_path)
	mislukt = []
	assert app.lees_dealtype_override({"Ondernemingsnummer": "0123.456.789", "Boekjaar": "2024", "Bedrijfsnaam": "X"}, mislukt) is None
	(tmp_path / "0123456789_FY2024_dealtype.json").write_text('{"deal_type": "Primary"}', encoding="utf-8")
	assert app.lees_dealtype_override({"Ondernemingsnummer": "0123.456.789", "Boekjaar": "2024", "Bedrijfsnaam": "X"}, mislukt) is None
	assert mislukt == ["deal type X"]


# --- 2b. Personal holding ---------------------------------------------------------------------

def test_personal_holding_is_a_primary_buyout():
	soort, toelichting = dealtype.bepaal(eigendom("persoonlijke_holding"))
	assert soort == labels.DEAL_PRIMARY
	assert toelichting == "Held via a personal holding of GREEN HILL I bv: a primary buyout"


def test_group_subsidiary_stays_a_carve_out_and_unknown_stays_unknown():
	assert dealtype.bepaal(eigendom("groepsdochter"))[0] == labels.DEAL_CARVE_OUT
	assert dealtype.bepaal(eigendom("onbekend"))[0] == labels.DEAL_UNKNOWN
	assert dealtype.bepaal(None)[0] == labels.DEAL_UNKNOWN


def test_unknown_blocks_strong():
	status = bepaal_status(cascade_rij(Dealtype=labels.DEAL_UNKNOWN))
	assert status.startswith(labels.STATUS_POSSIBLE) and "Unknown deal" in status


def test_schema_accepts_the_new_type_and_still_every_old_one():
	for soort in ("zelfstandig", "groepsdochter", "pe_backed", "onbekend", "persoonlijke_holding"):
		Eigendom.model_validate({**eigendom(soort), "citaat": "x"})
	assert labels.OWNERSHIP_TYPES["persoonlijke_holding"] == "Personal holding"


def test_every_ownership_type_is_defined_in_the_text_prompt():
	"""Gemini sees the schema values and their definitions: a type without a definition is guessed from its name."""
	soorten = Eigendom.model_fields["type"].annotation.__args__
	assert "persoonlijke_holding" in soorten
	for soort in soorten:
		assert f"- {soort}:" in config.SYSTEEM_PROMPT, soort
	tekst = " ".join(config.SYSTEEM_PROMPT.split())
	assert "controlled by natural persons (founders, family or management)" in tekst
	assert "the quote must come from the shareholder structure or the list of participations" in tekst


def test_existing_text_caches_still_validate():
	"""Adding a type must not invalidate a cached Gemini answer: every tekst_*.json in cache_json still validates."""
	from main import lees_cache

	caches = sorted(config.CACHE_FOLDER.glob("tekst_*.json"))
	if not caches:
		pytest.skip("no local text cache (cache_json is not in git)")
	assert all(lees_cache(pad) is not None for pad in caches)


# --- The second pass follows Python's deal type ------------------------------------------------

def test_second_pass_gets_the_final_deal_type_and_the_instruction(cijfers):
	rij = bouw_dataframe([{**cijfers, "AI_Eigendom": eigendom("groepsdochter"), "Dealtype_Override": OVERRIDE}]).iloc[0]
	prompt = bouw_oordeel_prompt(rij)
	assert '"Dealtype": "Primary"' in prompt
	assert f'"Dealtype_Toelichting": "Primary (analyst override: {OVERRIDE["reden"]})"' in prompt
	assert "Do not use a deal type of your own" in " ".join(config.OORDEEL_PROMPT.split())
