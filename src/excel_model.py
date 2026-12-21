"""The company workbook: a live, formula-driven 3-statement LBO model.

Tabs: Executive Summary, Inputs & Assumptions (every input: scenario selector, transaction
inputs, EBITDA ledger and the AI proposal / override / used blocks), 3-Statement Model and
LBO Analysis (calculation only). All forecast cells are
Excel formulas that follow lbo_model.py line by line: sweep on excess cash flow, RCF, goodwill,
financing fees and tax rules. Interest runs on opening balances, so there is no circular
reference. The AI proposals are inputs; a user override flows through everything live.

Every row is declared first (key, label, format, formulas) and the row numbers are fixed
before any formula is written, so a formula can name any row on any tab. The returned map
of addresses lets the reconciliation test read the key cells.
"""
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule, DataBarRule
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.datavalidation import DataValidation

from . import assumpties, config, labels, normalisaties, sensitiviteit
from . import excel_stijl as stijl
from .lbo_model import covenant_drempels, net_debt_formule

HOOFD = 4  # rows above the data: title, checks, LBO year, fiscal year
GROOTTE_KLEIN = 8
ZIJDE_MODEL = "'" + labels.TAB_MODEL + "'!"
ZIJDE_LBO = "'" + labels.TAB_LBO + "'!"
ZIJDE_INP = "'" + labels.TAB_INPUTS + "'!"
PURE_LINK = re.compile(r"^=-?'[^']+'!\$?[A-Z]+\$?\d+$")
PURE_NAAM = re.compile(r"^=-?([A-Z][A-Za-z]*_[A-Za-z_]+)$")  # a named cell: a link when it lives on another tab


class Kolommen:
	"""The same column layout on every tab: label, unit, actuals, closing, five forecast years."""

	def __init__(self, aantal_hist):
		self.hist = list(range(3, 3 + aantal_hist))
		self.closing = 3 + aantal_hist
		self.jaren = list(range(self.closing + 1, self.closing + 1 + assumpties.JAREN))
		self.laatste_jaar = self.jaren[-1]
		self.rationale = self.laatste_jaar + 1
		self.source = self.rationale + 1
		self.confidence = self.source + 1
		self.flag = self.confidence + 1
		self.overrides = self.flag + 1
		self.alle = self.hist + [self.closing] + self.jaren

	def letter(self, kolom):
		return get_column_letter(kolom)


class Ctx:
	"""Cell references for one column, so a formula reads like the Python model."""

	def __init__(self, kol, rijen, blad, kolom, jaar=0):
		self.kol = kol
		self.r = rijen
		self.blad = blad
		self.kolom = kolom
		self.jaar = jaar
		self.k = get_column_letter(kolom)
		self.vk = get_column_letter(kolom - 1)
		self.nul = get_column_letter(kol.closing)
		self.laatste_a = get_column_letter(kol.hist[-1])

	def h(self, sleutel):
		"""This column on this tab."""
		return f"{self.k}{self.r[self.blad][sleutel]}"

	def p(self, sleutel):
		"""Previous column on this tab."""
		return f"{self.vk}{self.r[self.blad][sleutel]}"

	def z(self, sleutel):
		"""The closing column on this tab, fixed."""
		return f"${self.nul}${self.r[self.blad][sleutel]}"

	def a(self, sleutel):
		"""The last actual column on this tab."""
		return f"{self.laatste_a}{self.r[self.blad][sleutel]}"

	def _ander(self, sleutel, kolom):
		if self.blad == "model":
			return f"{ZIJDE_LBO}{kolom}{self.r['lbo'][sleutel]}"
		return f"{ZIJDE_MODEL}{kolom}{self.r['model'][sleutel]}"

	def x(self, sleutel):
		"""This column on the other tab."""
		return self._ander(sleutel, self.k)

	def xp(self, sleutel):
		"""The previous column on the other tab."""
		return self._ander(sleutel, self.vk)

	def xz(self, sleutel):
		"""The closing column on the other tab."""
		return self._ander(sleutel, self.nul)

	def xa(self, sleutel):
		"""The last actual column on the other tab."""
		return self._ander(sleutel, self.laatste_a)


@dataclass
class Rij:
	sleutel: str
	fmt: str = stijl.FMT_BEDRAG
	stijl: str = "normaal"  # normaal, subtotaal or eindtotaal
	hist: Optional[Callable] = None  # value from the historical row: hardcoded, blue
	hist_f: Optional[Callable] = None  # formula in the actual columns
	closing: Optional[Callable] = None
	jaar: Optional[Callable] = None
	label: Optional[str] = None
	hulp: bool = False  # helper row: grouped and collapsed by default
	rente: Optional[str] = None  # the named rate shown in the unit column (interest rows)


@dataclass
class Sectie:
	titel: str


def _waarde(regels, sleutel, teken=1):
	waarde = regels.get(sleutel)
	if waarde is None or pd.isna(waarde):
		return None
	return teken * waarde


def _kolom_som(eerste, laatste):
	return lambda c: f"=SUM({c.h(eerste)}:{c.h(laatste)})"


def _rijen_model():
	"""The 3-Statement Model below the assumption block. Costs are negative, as in the statements."""
	def constant(sleutel):
		return lambda c: f"={c.p(sleutel)}"

	def met_omzet(sleutel):
		return lambda c: f"={c.z(sleutel)}*{c.h('rev_ann')}/{c.z('rev_ann')}"

	def mutatie_activa(sleutel):
		return lambda c: f"={c.p(sleutel)}-{c.h(sleutel)}"

	def mutatie_passiva(sleutel):
		return lambda c: f"={c.h(sleutel)}-{c.p(sleutel)}"

	return [
		Sectie(labels.SECTION_BUILD),
		Rij(
			"rev_ann",
			closing=lambda c: f"={c.a('rev')}",
			jaar=lambda c: f"={c.p('rev_ann')}*(1+{c.h('a_volumegroei')})*(1+{c.h('a_prijsgroei')})",
		),
		Rij(
			"pers_ann",
			closing=lambda c: f"=-{c.a('pers')}",
			jaar=lambda c: (
				f"={c.p('pers_ann')}*(1+{c.h('a_volumegroei')}*{c.h('a_vte_elasticiteit')})"
				f"*(1+{c.h('a_loonindexering')})"
			),
		),
		Rij(
			"fte",
			fmt=stijl.FMT_GETAL,
			hist=lambda r: _waarde(r, "VTE"),
			closing=lambda c: f'=IF({c.a("fte")}="","",{c.a("fte")})',
			jaar=lambda c: f'=IF({c.p("fte")}="","",{c.p("fte")}*(1+{c.h("a_volumegroei")}*{c.h("a_vte_elasticiteit")}))',
		),
		Rij(
			"kost_fte",
			hist=lambda r: _waarde(r, "Kost_Per_VTE"),
			jaar=lambda c: f'=IF({c.h("fte")}="","",{c.h("pers_ann")}/{c.h("fte")})',
		),
		Sectie(labels.SECTION_IS),
		Rij("rev", hist=lambda r: _waarde(r, "Omzet"), jaar=lambda c: f"={c.h('rev_ann')}*{c.h('fractie')}"),
		Rij(
			"cogs",
			hist=lambda r: _waarde(r, "Inkoop", -1),
			jaar=lambda c: f"=-{c.h('rev_ann')}*{c.h('a_inkoop_pct')}*{c.h('fractie')}",
		),
		Rij("pers", hist=lambda r: _waarde(r, "Personeel", -1), jaar=lambda c: f"=-{c.h('pers_ann')}*{c.h('fractie')}"),
		Rij(
			"opex",
			hist=lambda r: _waarde(r, "Overige_Kosten", -1),
			jaar=lambda c: f"=-{c.h('rev_ann')}*{c.h('a_overige_kosten_pct')}*{c.h('fractie')}",
		),
		Rij("ebitda", stijl="subtotaal", hist_f=_kolom_som("rev", "opex"), jaar=_kolom_som("rev", "opex")),
		Rij("da", hist=lambda r: _waarde(r, "Afschrijvingen", -1), jaar=lambda c: f"=-{c.h('da_total')}"),
		Rij("gw", jaar=lambda c: f"=-{c.h('gw_amort')}"),
		Rij("nonrec", hist=lambda r: _waarde(r, "Niet_Recurrent", -1)),
		Rij("ebit", stijl="subtotaal", hist_f=_kolom_som("ebitda", "nonrec"), jaar=_kolom_som("ebitda", "nonrec")),
		Rij("int_exp", jaar=lambda c: f"=-{c.x('i_total')}"),
		Rij("fee_am", jaar=lambda c: f"=-{c.h('fee_amort')}"),
		Rij("int_inc", jaar=lambda c: f"={c.x('i_income')}"),
		Rij("fin_res", hist=lambda r: _waarde(r, "Financieel_Resultaat"), jaar=_kolom_som("int_exp", "int_inc")),
		Rij(
			"ebt",
			stijl="subtotaal",
			hist_f=lambda c: f"={c.h('ebit')}+{c.h('fin_res')}",
			jaar=lambda c: f"={c.h('ebit')}+{c.h('fin_res')}",
		),
		Rij("tax", hist=lambda r: _waarde(r, "Belasting", -1), jaar=lambda c: f"=-{c.h('tax_calc')}"),
		Rij(
			"ni",
			stijl="eindtotaal",
			hist_f=lambda c: f"={c.h('ebt')}+{c.h('tax')}",
			jaar=lambda c: f"={c.h('ebt')}+{c.h('tax')}",
		),
		Sectie(labels.SECTION_TAX),
		Rij("fin_cost", jaar=lambda c: f"={c.x('i_total')}+{c.h('fee_amort')}"),
		Rij(
			"deductible",
			jaar=lambda c: (
				f"=IF({c.h('jaar_nr')}<Interest_Deduct_From,0,MIN({c.h('fin_cost')},"
				f"MAX(Interest_Cap_EUR*{c.h('fractie')},{c.h('ebitda')}*Interest_Cap_Pct)+{c.h('int_inc')}))"
			),
		),
		Rij(
			"taxable",
			jaar=lambda c: f"={c.h('ebitda')}-{c.h('da_total')}+{c.h('int_inc')}-{c.h('deductible')}",
		),
		Rij(
			"tax_calc",
			jaar=lambda c: (
				f"=IF({c.h('taxable')}<=0,0,IF(SME_Rate_On=1,MIN({c.h('taxable')},SME_Bracket)*SME_Rate"
				f"+({c.h('taxable')}-MIN({c.h('taxable')},SME_Bracket))*Tax_Rate,{c.h('taxable')}*Tax_Rate))"
			),
		),
		Sectie(labels.SECTION_BS),
		Rij("goodwill", closing=lambda c: "=Goodwill_At_Closing", jaar=lambda c: f"={c.p('goodwill')}-{c.h('gw_amort')}"),
		Rij("fin_fees", closing=lambda c: "=Financing_Fees", jaar=lambda c: f"={c.p('fin_fees')}-{c.h('fee_amort')}"),
		Rij(
			"ppe",
			hist=lambda r: _waarde(r, "Vaste_Activa"),
			closing=lambda c: f"={c.a('ppe')}",
			jaar=lambda c: f"={c.p('ppe')}+{c.h('capex')}-{c.h('da_total')}",
		),
		Rij(
			"fin_fa",
			hist=lambda r: _waarde(r, "Financiele_Vaste_Activa"),
			closing=lambda c: f"={c.a('fin_fa')}",
			jaar=constant("fin_fa"),
		),
		Rij(
			"inv",
			hist=lambda r: _waarde(r, "Voorraden"),
			closing=lambda c: f"={c.a('inv')}",
			jaar=lambda c: f"={c.h('a_dio')}/Days_Year*{c.h('rev_ann')}*Goods_Basis",
		),
		Rij(
			"ar",
			hist=lambda r: _waarde(r, "Handelsvorderingen"),
			closing=lambda c: f"={c.a('ar')}",
			jaar=lambda c: f"={c.h('a_dso')}/Days_Year*{c.h('rev_ann')}",
		),
		Rij(
			"oth_op",
			hist=lambda r: _waarde(r, "Overige_Activa_Operationeel"),
			closing=lambda c: f"={c.a('oth_op')}",
			jaar=met_omzet("oth_op"),
		),
		Rij(
			"oth_nonop",
			hist=lambda r: _waarde(r, "Overige_Activa_Niet_Operationeel"),
			closing=lambda c: f"={c.a('oth_nonop')}-Intercompany_Settled",
			jaar=constant("oth_nonop"),
		),
		Rij(
			"nwc_norm",
			closing=lambda c: "=0",
			jaar=lambda c: "=Uses_NWC_Cash",
		),
		Rij(
			"cash",
			hist=lambda r: _waarde(r, "Cash"),
			closing=lambda c: "=Min_Cash+Uses_NWC_Cash",
			jaar=lambda c: f"={c.h('cf_end')}",
		),
		Rij(
			"ta",
			stijl="eindtotaal",
			hist_f=_kolom_som("goodwill", "cash"),
			closing=_kolom_som("goodwill", "cash"),
			jaar=_kolom_som("goodwill", "cash"),
		),
		Rij(
			"equity",
			hist=lambda r: _waarde(r, "Eigen_Vermogen"),
			closing=lambda c: "=Sponsor_Equity",
			jaar=lambda c: f"={c.p('equity')}+{c.h('ni')}-{c.x('w_div')}",
		),
		Rij("exist_debt", hist=lambda r: _waarde(r, "Senior_Lening")),
		Rij("senior", closing=lambda c: f"={c.x('d_senior')}", jaar=lambda c: f"={c.x('d_senior')}"),
		Rij("rcf", closing=lambda c: f"={c.x('d_rcf')}", jaar=lambda c: f"={c.x('d_rcf')}"),
		Rij("vendor", closing=lambda c: f"={c.x('d_vendor')}", jaar=lambda c: f"={c.x('d_vendor')}"),
		Rij(
			"ap",
			hist=lambda r: _waarde(r, "Handelsschulden"),
			closing=lambda c: f"={c.a('ap')}",
			jaar=lambda c: f"={c.h('a_dpo')}/Days_Year*{c.h('rev_ann')}*Purchases_Basis",
		),
		Rij(
			"adv",
			hist=lambda r: _waarde(r, "Vooruitbetalingen"),
			closing=lambda c: f"={c.a('adv')}",
			jaar=lambda c: f"={c.h('a_dagen_vooruitbetaling')}/Days_Year*{c.h('rev_ann')}",
		),
		Rij(
			"soc",
			hist=lambda r: _waarde(r, "Sociale_Schulden"),
			closing=lambda c: f"={c.a('soc')}",
			jaar=lambda c: f"=IF({c.z('pers_ann')}>0,{c.z('soc')}*{c.h('pers_ann')}/{c.z('pers_ann')},{c.z('soc')})",
		),
		Rij(
			"oth_l",
			hist=lambda r: _waarde(r, "Overige_Passiva"),
			closing=lambda c: f"={c.a('oth_l')}-Debt_Like_Items",
			jaar=met_omzet("oth_l"),
		),
		Rij(
			"tl",
			stijl="eindtotaal",
			hist_f=_kolom_som("equity", "oth_l"),
			closing=_kolom_som("equity", "oth_l"),
			jaar=_kolom_som("equity", "oth_l"),
		),
		Rij(
			"bs_check",
			hist_f=lambda c: f"=ABS({c.h('ta')}-{c.h('tl')})",
			closing=lambda c: f"=ABS({c.h('ta')}-{c.h('tl')})",
			jaar=lambda c: f"=ABS({c.h('ta')}-{c.h('tl')})",
		),
		Sectie(labels.SECTION_CF),
		Rij("cf_ni", jaar=lambda c: f"={c.h('ni')}"),
		Rij("cf_da", jaar=lambda c: f"={c.h('da_total')}"),
		Rij("cf_gw", jaar=lambda c: f"={c.h('gw_amort')}"),
		Rij("cf_fee", jaar=lambda c: f"={c.h('fee_amort')}"),
		Rij("cf_pik", jaar=lambda c: f"={c.x('i_vendor')}" if config.LBO_VENDOR_LOAN_PIK else "=0"),
		Rij("cf_inv", jaar=mutatie_activa("inv")),
		Rij("cf_ar", jaar=mutatie_activa("ar")),
		Rij("cf_oth", jaar=mutatie_activa("oth_op")),
		Rij("cf_nwcn", jaar=mutatie_activa("nwc_norm")),
		Rij("cf_ap", jaar=mutatie_passiva("ap")),
		Rij("cf_adv", jaar=mutatie_passiva("adv")),
		Rij("cf_soc", jaar=mutatie_passiva("soc")),
		Rij("cf_othl", jaar=mutatie_passiva("oth_l")),
		Rij("cfo", stijl="subtotaal", jaar=_kolom_som("cf_ni", "cf_othl")),
		Rij("cf_capex", jaar=lambda c: f"=-{c.h('capex')}"),
		Rij("cf_pre", stijl="subtotaal", jaar=lambda c: f"={c.h('cfo')}+{c.h('cf_capex')}"),
		Rij("cf_mand", jaar=lambda c: f"=-{c.x('d_mand')}"),
		Rij("cf_sweep", jaar=lambda c: f"=-{c.x('d_sweep')}"),
		Rij("cf_draw", jaar=lambda c: f"={c.x('d_draw')}"),
		Rij("cf_repay", jaar=lambda c: f"=-{c.x('d_repay')}"),
		Rij("cf_div", jaar=lambda c: f"=-{c.x('w_div')}"),
		Rij("cff", stijl="subtotaal", jaar=_kolom_som("cf_mand", "cf_div")),
		Rij("cf_net", stijl="subtotaal", jaar=lambda c: f"={c.h('cf_pre')}+{c.h('cff')}"),
		Rij("cf_open", jaar=lambda c: f"={c.p('cash')}"),
		Rij("cf_end", stijl="eindtotaal", jaar=lambda c: f"={c.h('cf_open')}+{c.h('cf_net')}"),
		Sectie(labels.SECTION_SCHEDULES),
		Rij("capex", hist=lambda r: _waarde(r, "Capex"), jaar=lambda c: f"={c.h('rev')}*{c.h('a_capex_pct')}"),
		Rij(
			"rest",
			closing=lambda c: f"={c.h('ppe')}",
			jaar=lambda c: f"={c.p('rest')}-{c.h('da_exist')}",
		),
		Rij(
			"da_exist",
			jaar=lambda c: f"=MIN({c.p('rest')},{c.z('ppe')}*{c.h('a_da_pct')}*{c.h('fractie')})",
		),
		*[_vintage_rij(jaar) for jaar in range(1, assumpties.JAREN + 1)],
		Rij("da_new", stijl="subtotaal", jaar=_kolom_som("vintage_1", f"vintage_{assumpties.JAREN}")),
		Rij("da_total", stijl="subtotaal", jaar=lambda c: f"={c.h('da_exist')}+{c.h('da_new')}"),
		Rij(
			"gw_amort",
			jaar=lambda c: f"=MIN(MAX({c.p('goodwill')},0),MAX({c.z('goodwill')},0)/Goodwill_Life*{c.h('fractie')})",
		),
		Rij(
			"fee_amort",
			jaar=lambda c: f"=MIN({c.p('fin_fees')},{c.z('fin_fees')}/Senior_Tenor*{c.h('fractie')})",
		),
		Sectie(labels.SECTION_CHECKS),
		Rij("check_cash", jaar=lambda c: f"=ABS({c.h('cf_end')}-{c.x('w_end')})"),
		Rij(
			"senior_rebuilt",
			closing=lambda c: f"={c.xz('d_senior')}",
			jaar=lambda c: f"={c.p('senior_rebuilt')}-{c.x('d_mand')}-{c.x('d_sweep')}",
		),
		Rij(
			"rcf_rebuilt",
			closing=lambda c: f"={c.xz('d_rcf')}",
			jaar=lambda c: f"={c.p('rcf_rebuilt')}+{c.x('d_draw')}-{c.x('d_repay')}",
		),
		Rij(
			"check_debt",
			closing=lambda c: f"=ABS({c.h('senior_rebuilt')}-{c.h('senior')})+ABS({c.h('rcf_rebuilt')}-{c.h('rcf')})",
			jaar=lambda c: f"=ABS({c.h('senior_rebuilt')}-{c.h('senior')})+ABS({c.h('rcf_rebuilt')}-{c.h('rcf')})",
		),
	]


def _vintage_rij(vintage):
	"""Straight-line D&A of the capex of one year, from the year of purchase, never above its cost."""
	def formule(c):
		if c.jaar < vintage:
			return None
		bron = f"${get_column_letter(c.kol.jaren[vintage - 1])}{c.r['model']['capex']}"
		sleutel = f"vintage_{vintage}"
		grens = f"{bron}/Capex_Life*{c.h('fractie')}"
		if c.jaar == vintage:
			return f"=MIN({bron},{grens})"
		eerste = f"${get_column_letter(c.kol.jaren[vintage - 1])}{c.r['model'][sleutel]}"
		return f"=MIN({bron}-SUM({eerste}:{c.p(sleutel)}),{grens})"

	return Rij(f"vintage_{vintage}", jaar=formule, label=labels.ROW_LABELS["vintage"].format(year=vintage), hulp=True)


def _rijen_lbo():
	"""Debt schedule, waterfall, covenants and returns of the LBO Analysis, year by year."""
	return [
		Sectie(labels.SECTION_DEBT),
		Rij("d_senior_open", jaar=lambda c: f"={c.p('d_senior')}"),
		Rij(
			"d_mand",
			jaar=lambda c: f"=MIN({c.h('d_senior_open')},{c.z('d_senior')}*Senior_Amortisation*{c.x('fractie')})",
		),
		Rij("d_sweep", jaar=lambda c: f"={c.h('w_sweep')}"),
		Rij(
			"d_senior",
			stijl="subtotaal",
			closing=lambda c: "=Senior_Amount",
			jaar=lambda c: f"=MAX(0,{c.h('d_senior_open')}-{c.h('d_mand')}-{c.h('d_sweep')})",
		),
		Rij("d_rcf_open", jaar=lambda c: f"={c.p('d_rcf')}"),
		Rij("d_draw", jaar=lambda c: f"={c.h('w_draw')}"),
		Rij("d_repay", jaar=lambda c: f"={c.h('w_repay')}"),
		Rij(
			"d_rcf",
			stijl="subtotaal",
			closing=lambda c: "=RCF_At_Closing",
			jaar=lambda c: f"=MAX(0,{c.h('d_rcf_open')}+{c.h('d_draw')}-{c.h('d_repay')})",
		),
		Rij("d_rcf_room", jaar=lambda c: f"=RCF_Limit-{c.h('d_rcf')}"),
		Rij("d_vendor_open", jaar=lambda c: f"={c.p('d_vendor')}"),
		# PIK: the interest is added to the balance and repaid with the principal at exit
		Rij("d_pik", jaar=lambda c: f"={c.h('i_vendor')}" if config.LBO_VENDOR_LOAN_PIK else "=0"),
		Rij(
			"d_vendor",
			stijl="subtotaal",
			closing=lambda c: "=Vendor_Amount",
			jaar=lambda c: f"={c.h('d_vendor_open')}+{c.h('d_pik')}",
		),
		Sectie(labels.SECTION_INTEREST),
		Rij("i_senior", rente="Senior_Rate", jaar=lambda c: f"={c.h('d_senior_open')}*Senior_Rate*{c.x('fractie')}"),
		Rij("i_rcf", rente="RCF_Rate", jaar=lambda c: f"={c.h('d_rcf_open')}*RCF_Rate*{c.x('fractie')}"),
		Rij(
			"i_commit", rente="RCF_Commitment_Fee",
			jaar=lambda c: f"=(RCF_Limit-{c.h('d_rcf_open')})*RCF_Commitment_Fee*{c.x('fractie')}",
		),
		Rij("i_vendor", rente="Vendor_Rate", jaar=lambda c: f"={c.h('d_vendor_open')}*Vendor_Rate*{c.x('fractie')}"),
		Rij("i_total", stijl="subtotaal", jaar=_kolom_som("i_senior", "i_vendor")),
		Rij("i_income", rente="Cash_Rate", jaar=lambda c: f"=MAX({c.h('w_open')},0)*Cash_Rate*{c.x('fractie')}"),
		Sectie(labels.SECTION_WATERFALL),
		Rij("w_ebitda", jaar=lambda c: f"={c.x('ebitda')}"),
		Rij("w_tax", jaar=lambda c: f"={c.x('tax')}"),
		Rij("w_capex", jaar=lambda c: f"=-{c.x('capex')}"),
		Rij(
			"w_twc",
			jaar=lambda c: f"={c.x('cf_inv')}+{c.x('cf_ar')}+{c.x('cf_nwcn')}+{c.x('cf_ap')}+{c.x('cf_adv')}",
		),
		Rij("w_oth", jaar=lambda c: f"={c.x('cf_oth')}+{c.x('cf_soc')}+{c.x('cf_othl')}"),
		Rij(
			"w_int",
			jaar=lambda c: f"=-({c.h('i_total')}-{c.h('i_vendor')})" if config.LBO_VENDOR_LOAN_PIK else f"=-{c.h('i_total')}",
		),
		Rij("w_inc", jaar=lambda c: f"={c.h('i_income')}"),
		Rij("w_fcf", stijl="subtotaal", jaar=_kolom_som("w_ebitda", "w_inc")),
		Rij("w_mand", jaar=lambda c: f"=-{c.h('d_mand')}"),
		Rij("w_ecf", stijl="subtotaal", jaar=lambda c: f"={c.h('w_fcf')}+{c.h('w_mand')}"),
		Rij("w_open", jaar=lambda c: f"={c.xp('cash')}"),
		Rij("w_pos", hulp=True, jaar=lambda c: f"={c.h('w_open')}+{c.h('w_ecf')}-Min_Cash"),
		Rij("w_draw", jaar=lambda c: f"=MIN(MAX(0,-{c.h('w_pos')}),RCF_Limit-{c.h('d_rcf_open')})"),
		Rij("w_repay", jaar=lambda c: f"=MIN(MAX(0,{c.h('w_pos')}),{c.h('d_rcf_open')})"),
		Rij(
			"w_sweep",
			jaar=lambda c: (
				f"=MIN(MAX(0,{c.h('w_ecf')}-{c.h('w_repay')})*Cash_Sweep_Pct,"
				f"MAX(0,{c.h('w_pos')}-{c.h('w_repay')}),{c.h('d_senior_open')}-{c.h('d_mand')})"
			),
		),
		Rij(
			"w_vrij",
			jaar=lambda c: f"=MIN({c.h('w_ecf')},{c.h('w_pos')})-{c.h('w_repay')}-{c.h('w_sweep')}",
		),
		Rij("w_res", hulp=True, jaar=lambda c: f"=MAX(0,{c.p('res_close')}+{c.x('ni')})"),
		Rij(
			"w_div",
			jaar=lambda c: (
				f"=IF({c.h('d_rcf')}=0,MIN(MAX(0,{c.h('w_vrij')})*Dividend_Pct,{c.h('w_res')}),0)"
			),
		),
		Rij(
			"w_end",
			stijl="eindtotaal",
			jaar=lambda c: (
				f"={c.h('w_open')}+{c.h('w_ecf')}+{c.h('w_draw')}-{c.h('w_repay')}-{c.h('w_sweep')}-{c.h('w_div')}"
			),
		),
		Rij(
			"res_close",
			hulp=True,
			closing=lambda c: 0,
			jaar=lambda c: f"={c.p('res_close')}+{c.x('ni')}-{c.h('w_div')}",
		),
		Sectie(labels.SECTION_COVENANTS),
		Rij("c_cfads", jaar=lambda c: _cfads_formule(c)),
		Rij("c_icr", fmt=stijl.FMT_RATIO, jaar=lambda c: _icr_formule(c)),
		# A blank minimum is not tested (unitranche: leverage covenant only): the room stays empty, so the status
		# ignores it. Typing a value in the input switches the test on, live
		Rij("c_icr_min", fmt=stijl.FMT_MULT, hulp=True, jaar=lambda c: "=Min_ICR"),
		Rij("c_icr_room", fmt=stijl.FMT_RATIO, jaar=lambda c: f'=IF(OR({c.h("c_icr")}="",ISBLANK(Min_ICR)),"",{c.h("c_icr")}-{c.h("c_icr_min")})'),
		Rij("c_dscr", fmt=stijl.FMT_RATIO, jaar=lambda c: _dscr_formule(c)),
		Rij("c_dscr_min", fmt=stijl.FMT_MULT, hulp=True, jaar=lambda c: "=Min_DSCR"),
		Rij("c_dscr_room", fmt=stijl.FMT_RATIO, jaar=lambda c: f'=IF(OR({c.h("c_dscr")}="",ISBLANK(Min_DSCR)),"",{c.h("c_dscr")}-{c.h("c_dscr_min")})'),
		Rij(
			"nd_bank",
			closing=lambda c: _net_debt_formule(c, "Bank"),
			jaar=lambda c: _net_debt_formule(c, "Bank"),
		),
		Rij(
			"nd_val",
			closing=lambda c: _net_debt_formule(c, "Val"),
			jaar=lambda c: _net_debt_formule(c, "Val"),
		),
		Rij("c_lev", fmt=stijl.FMT_MULT, jaar=lambda c: _leverage_formule(c)),
		Rij(
			"c_lev_total",
			fmt=stijl.FMT_MULT,
			jaar=lambda c: (
				f'=IF({c.h("w_ebitda")}/{c.x("fractie")}>0,{c.h("nd_bank")}/({c.h("w_ebitda")}/{c.x("fractie")}),"")'
			),
		),
		Rij("c_lev_max", fmt=stijl.FMT_MULT, hulp=True, jaar=lambda c: "=Max_Leverage"),
		Rij("c_lev_room", fmt=stijl.FMT_MULT, jaar=lambda c: f'=IF({c.h("c_lev")}="","",{c.h("c_lev_max")}-{c.h("c_lev")})'),
		Rij(
			"c_status",
			fmt="@",
			jaar=lambda c: (
				f'=IF(OR({c.h("w_ebitda")}<=0,N({c.h("c_icr_room")})<0,N({c.h("c_dscr_room")})<0,N({c.h("c_lev_room")})<0),'
				f'"{labels.COVENANTS_BREACHED}","{labels.COVENANTS_OK}")'
			),
		),
	]


def _bankrente(c):
	"""Interest the senior lenders test: senior, RCF and commitment fee (plus the vendor loan if not subordinated)."""
	if config.LBO_COVENANT_DEFINITIE == "oud":
		return c.h("i_total")
	rente = f"{c.h('i_senior')}+{c.h('i_rcf')}+{c.h('i_commit')}"
	return rente if config.LBO_VENDOR_ACHTERGESTELD else f"{rente}+{c.h('i_vendor')}"


def _cfads_formule(c):
	"""EBITDA - tax - capex - change in working capital and other operating items (all signed as cash flows)."""
	if config.LBO_COVENANT_DEFINITIE == "oud":
		return f"={c.h('w_ebitda')}+{c.h('w_tax')}+{c.h('w_capex')}"
	# The NWC normalisation is funded at closing (cash retained), so it is not part of the debt service capacity
	return f"={c.h('w_ebitda')}+{c.h('w_tax')}+{c.h('w_capex')}+{c.h('w_twc')}-{c.x('cf_nwcn')}+{c.h('w_oth')}"


def _icr_formule(c):
	rente = _bankrente(c)
	return f'=IF(({rente})>0,{c.h("w_ebitda")}/({rente}),"")'


def _dscr_formule(c):
	dienst = f"{_bankrente(c)}+{c.h('d_mand')}"
	return f'=IF(({dienst})>0,{c.h("c_cfads")}/({dienst}),"")'


def _leverage_formule(c):
	"""Senior net debt / EBITDA (bank), or all financial debt as before ('oud')."""
	ebitda = f"({c.h('w_ebitda')}/{c.x('fractie')})"
	schuld = c.h("nd_bank") if config.LBO_COVENANT_DEFINITIE == "oud" else f"({c.h('d_senior')}+{c.h('d_rcf')}-{c.x('cash')})"
	return f'=IF({ebitda}>0,{schuld}/{ebitda},"")'


def _net_debt_formule(c, doel):
	"""Same definitions as lbo_model.net_debt: the two switches come from config."""
	cash = c.x("cash")
	return (
		f"={c.h('d_senior')}+{c.h('d_rcf')}+{c.h('d_vendor')}-IF({doel}_Excess_Only=1,{cash}-Min_Cash,{cash})"
	)


STRUCTUUR_RIJEN = (
	"dc_multiple", "dc_eur", "dc_binding", "atp_senior", "atp_multiple", "atp_ev", "atp_headroom", "atp_equity",
	"atp_ai_multiple", "atp_ai_headroom", "dc_live",
)


INGEKLAPTE_GROEPEN = ("settings",)  # technical switches: grouped and collapsed by default


RISICO_BREEDTES = (11, 22, 14, 10, 12, 120)  # severity, category, source, in score, page/effect, text
GRAFIEK_RIJEN = 18  # room for the value creation chart below the bridge
VC_RIJEN = ("vc_start", "vc_growth", "vc_multiple", "vc_debt", "vc_fees", "vc_div", "vc_end", "vc_check")


def _invoer(rij):
	"""The transaction inputs: (group, name, value, format). All are blue, all live."""
	bank = config.NET_DEBT_DEFINITIES["bank_covenant"]
	waardering = config.NET_DEBT_DEFINITIES["waardering"]
	drempels = covenant_drempels(float(rij["Genormaliseerde_EBITDA"]))  # None: this lender does not test it
	return [
		("valuation", "Entry_Multiple", float(rij["Instap_Multiple"]), stijl.FMT_MULT),
		("valuation", "Exit_Multiple", float(rij["Instap_Multiple"]), stijl.FMT_MULT),
		("valuation", "Target_IRR", config.LBO_MIN_IRR_PCT / 100, stijl.FMT_PCT),
		("senior", "Senior_Multiple", float(rij["Senior_Multiple"]), stijl.FMT_MULT),
		("senior", "Senior_Rate", float(rij["Senior_Rente_Pct"]) / 100, stijl.FMT_PCT),
		("senior", "Senior_Amortisation", float(rij["Senior_Aflossing_Pct"]) / 100, stijl.FMT_PCT),
		("senior", "Senior_Tenor", config.LBO_SENIOR_LOOPTIJD_JAAR, stijl.FMT_GETAL),
		("senior", "Cash_Sweep_Pct", config.LBO_CASH_SWEEP_PCT, stijl.FMT_PCT),
		("vendor", "Vendor_Pct_EV", config.LBO_VENDOR_LOAN_PCT_EV, stijl.FMT_PCT),
		("vendor", "Vendor_Rate", config.LBO_VENDOR_LOAN_RENTE, stijl.FMT_PCT),
		("rcf", "RCF_Limit_X", config.LBO_RCF_LIMIET_X_EBITDA, stijl.FMT_MULT),
		("rcf", "RCF_Rate", config.LBO_RCF_RENTE, stijl.FMT_PCT),
		("rcf", "RCF_Commitment_Fee", config.LBO_RCF_COMMITMENT_FEE, "0.00%"),
		("fees", "Transaction_Fee_Pct", config.LBO_TRANSACTIEKOSTEN_PCT, stijl.FMT_PCT),
		("fees", "Financing_Fee_Pct", config.LBO_FINANCIERINGSKOSTEN_PCT, stijl.FMT_PCT),
		("fees", "Cash_Rate", config.LBO_CASH_RENTE, stijl.FMT_PCT),
		("fees", "Dividend_Pct", config.LBO_DIVIDEND_PCT, stijl.FMT_PCT),
		("tax", "Tax_Rate", config.LBO_TAX_RATE, stijl.FMT_PCT),
		("tax", "SME_Rate_On", 1 if config.LBO_KMO_TARIEF_TOEPASSEN else 0, "0"),
		("tax", "SME_Rate", config.LBO_KMO_TARIEF, stijl.FMT_PCT),
		("tax", "SME_Bracket", config.LBO_KMO_SCHIJF, stijl.FMT_BEDRAG),
		("tax", "Interest_Deduct_From", config.LBO_RENTEAFTREK_VANAF_JAAR, "0"),
		("tax", "Interest_Cap_EUR", config.LBO_RENTEAFTREK_DREMPEL_EUR, stijl.FMT_BEDRAG),
		("tax", "Interest_Cap_Pct", config.LBO_RENTEAFTREK_EBITDA_PCT, stijl.FMT_PCT),
		("tax", "Goodwill_Life", config.LBO_GOODWILL_LOOPTIJD_JAAR, stijl.FMT_GETAL),
		("tax", "Capex_Life", config.LBO_CAPEX_LEVENSDUUR_JAAR, stijl.FMT_GETAL),
		("covenants", "Min_DSCR", drempels["dscr"], stijl.FMT_MULT),
		("covenants", "Min_ICR", drempels["icr"], stijl.FMT_MULT),
		("covenants", "Max_Leverage", drempels["leverage"], stijl.FMT_MULT),
		("covenants", "Target_Leverage", config.LBO_TARGET_END_LEVERAGE, stijl.FMT_MULT),
		("working", "Min_Cash_Months", config.MIN_CASH_MAANDEN_OPEX, stijl.FMT_GETAL),
		("working", "Min_Cash_Pct_Purchases", config.MIN_CASH_PCT_INKOOP, stijl.FMT_PCT),
		("working", "Goods_Basis", rij["Driver_Kosten_60_Pct"] / 100, stijl.FMT_PCT),
		("working", "Purchases_Basis", rij["Driver_Kosten_6061_Pct"] / 100, stijl.FMT_PCT),
		("settings", "Days_Year", config.DAGEN_PER_JAAR, "0"),
		("settings", "Months_Year", 12, "0"),
		("settings", "Bank_Excess_Only", 1 if bank["alleen_cash_boven_minimum"] else 0, "0"),
		("settings", "Bank_Debt_Like", 1 if bank["debt_like_meetellen"] else 0, "0"),
		("settings", "Val_Excess_Only", 1 if waardering["alleen_cash_boven_minimum"] else 0, "0"),
		("settings", "Val_Debt_Like", 1 if waardering["debt_like_meetellen"] else 0, "0"),
		("settings", "Check_Tolerance", 1, "0"),
	]


def _of_nul(waarde, terugval=0.0):
	return terugval if waarde is None or pd.isna(waarde) else float(waarde)


def _twc_laatste(rij):
	"""TWC of the last actual year: the peg when no peg can be calculated, so the adjustment is 0."""
	return sum(
		_of_nul(rij[veld]) * teken
		for veld, teken in (("Voorraden", 1), ("Handelsvorderingen", 1), ("Handelsschulden", -1), ("Ontvangen_Vooruitbetalingen", -1))
	)


def _enkelvoudig_lbo(rij):
	"""Single-value blocks of the LBO tab: (key, name, kind, content, format, style, section)."""
	return [
		("entry_ebitda", "Entry_EBITDA", "f", lambda c: f"={c.xa('ebitda')}+Ledger_Total", stijl.FMT_BEDRAG, "normaal"),
		("entry_ev", "Entry_EV", "f", lambda c: "=Entry_EBITDA*Entry_Multiple", stijl.FMT_BEDRAG, "subtotaal"),
		("fin_debt", "Financial_Debt", "f", lambda c: f"={c.xa('exist_debt')}", stijl.FMT_BEDRAG, "normaal"),
		("cash_br", "Cash_At_Signing", "i", float(rij["Liquide_Middelen"]), stijl.FMT_BEDRAG, "normaal"),
		("debt_like", "Debt_Like_Items", "i", float(rij["Debt_Like_Items"]), stijl.FMT_BEDRAG, "normaal"),
		("ic_cash", "Intercompany_Settled", "i", float(rij["Intercompany_Cash_Like"]), stijl.FMT_BEDRAG, "normaal"),
		(
			"min_req", "Min_Cash_Requirement", "f",
			lambda c: (
				f"=(-{c.xa('pers')}+MAX(0,-{c.xa('opex')}))*Min_Cash_Months/Months_Year"
				f"-{c.xa('cogs')}*Min_Cash_Pct_Purchases"
			),
			stijl.FMT_BEDRAG, "normaal",
		),
		("min_cash", "Min_Cash", "f", lambda c: "=MAX(0,MIN(Min_Cash_Requirement,Cash_At_Signing))", stijl.FMT_BEDRAG, "normaal"),
		(
			"net_debt_0", "Net_Debt_Target", "f",
			lambda c: (
				"=Financial_Debt+IF(Bank_Debt_Like=1,Debt_Like_Items,0)"
				"-IF(Bank_Excess_Only=1,Cash_At_Signing-Min_Cash,Cash_At_Signing)"
			),
			stijl.FMT_BEDRAG, "normaal",
		),
		(
			"adj_nd", "Adjusted_Net_Debt", "f",
			lambda c: (
				"=Financial_Debt+IF(Val_Debt_Like=1,Debt_Like_Items,0)"
				"-IF(Val_Excess_Only=1,Cash_At_Signing-Min_Cash,Cash_At_Signing)-Intercompany_Settled"
			),
			stijl.FMT_BEDRAG, "subtotaal",
		),
		("nwc_peg", "NWC_Peg", "i", _of_nul(rij["NWC_Peg"], _twc_laatste(rij)), stijl.FMT_BEDRAG, "normaal"),
		(
			"nwc_adj", "NWC_Adjustment", "f",
			lambda c: f"={c.xa('inv')}+{c.xa('ar')}-{c.xa('ap')}-{c.xa('adv')}-NWC_Peg",
			stijl.FMT_BEDRAG, "normaal",
		),
		(
			"eq_price", "Equity_Purchase_Price", "f", lambda c: "=Entry_EV-Adjusted_Net_Debt+NWC_Adjustment",
			stijl.FMT_BEDRAG, "eindtotaal",
		),
	]


def _bronnen_gebruik():
	return [
		("s_senior", "Senior_Amount", "f", lambda c: "=Entry_EBITDA*Senior_Multiple", stijl.FMT_BEDRAG, "normaal"),
		("s_vendor", "Vendor_Amount", "f", lambda c: "=Entry_EV*Vendor_Pct_EV", stijl.FMT_BEDRAG, "normaal"),
		("s_rcf", "RCF_At_Closing", "i", 0, stijl.FMT_BEDRAG, "normaal"),
		(
			"s_equity", "Sponsor_Equity", "f",
			lambda c: "=Entry_EV+Transaction_Fees+Financing_Fees-Senior_Amount-Vendor_Amount-RCF_At_Closing",
			stijl.FMT_BEDRAG, "normaal",
		),
		("s_total", "Total_Sources", "f", lambda c: "=Senior_Amount+Vendor_Amount+RCF_At_Closing+Sponsor_Equity", stijl.FMT_BEDRAG, "eindtotaal"),
		("u_equity", "Uses_Equity", "f", lambda c: "=Equity_Purchase_Price", stijl.FMT_BEDRAG, "normaal"),
		("u_debt", "Uses_Debt", "f", lambda c: "=Adjusted_Net_Debt", stijl.FMT_BEDRAG, "normaal"),
		("u_trans", "Transaction_Fees", "f", lambda c: "=Entry_EV*Transaction_Fee_Pct", stijl.FMT_BEDRAG, "normaal"),
		("u_fin", "Financing_Fees", "f", lambda c: "=Entry_EV*Financing_Fee_Pct", stijl.FMT_BEDRAG, "normaal"),
		("u_nwc", "Uses_NWC_Cash", "f", lambda c: "=-NWC_Adjustment", stijl.FMT_BEDRAG, "normaal"),
		(
			"u_total", "Total_Uses", "f", lambda c: "=Uses_Equity+Uses_Debt+Transaction_Fees+Financing_Fees+Uses_NWC_Cash",
			stijl.FMT_BEDRAG, "eindtotaal",
		),
		("su_check", "SU_Check", "f", lambda c: "=ABS(Total_Sources-Total_Uses)", stijl.FMT_BEDRAG, "normaal"),
		(
			"goodwill_0", "Goodwill_At_Closing", "f",
			lambda c: (
				"=Entry_EV+NWC_Adjustment+Transaction_Fees-("
				+ "+".join(c.xz(sleutel) for sleutel in ("ppe", "fin_fa", "inv", "ar", "oth_op", "oth_nonop"))
				+ "+Min_Cash-"
				+ "-".join(c.xz(sleutel) for sleutel in ("ap", "adv", "soc", "oth_l"))
				+ ")"
			),
			stijl.FMT_BEDRAG, "normaal",
		),
		("rcf_limit", "RCF_Limit", "f", lambda c: "=Entry_EBITDA*RCF_Limit_X", stijl.FMT_BEDRAG, "normaal"),
	]


class Bouwer:
	"""Writes one company workbook. The row numbers are known before any formula is written."""

	def __init__(self, rij, historiek):
		self.rij = rij
		self.historiek = historiek[-config.LBO_MAX_JAREN:]
		self.kol = Kolommen(len(self.historiek))
		self.pack = rij["LBO_Assumpties"]
		self.r = {"model": {}, "lbo": {}, "inp": {}}
		self.namen = {}
		self.wb = Workbook()
		self.ws_samenvatting = self.wb.active
		self.ws_samenvatting.title = labels.TAB_SUMMARY
		self.ws_inp = self.wb.create_sheet(labels.TAB_INPUTS)
		self.ws_model = self.wb.create_sheet(labels.TAB_MODEL)
		self.ws_lbo = self.wb.create_sheet(labels.TAB_LBO)
		self.ws_sens = self.wb.create_sheet(labels.TAB_SENSITIVITIES)
		self.ws_risico = self.wb.create_sheet(labels.TAB_RISKS)
		self.sens_basis = []
		self.override_cellen = []

	# ------------------------------------------------------------------ row layout
	def _plan_inputs(self):
		"""Inputs & Assumptions: selector, transaction inputs, ledger and the assumption blocks."""
		ri = self.r["inp"]
		rij_nr = HOOFD + 1
		self.scenario_rij = rij_nr + 1
		rij_nr += 11  # section, selector, list, index, override count, five-line legend and a blank line

		self.invoer = _invoer(self.rij)
		self.invoer_start = rij_nr
		rij_nr += 1
		vorige = None
		self.invoer_groepen = {}
		for groep, naam, _, _ in self.invoer:
			if groep != vorige:
				self.invoer_groepen[groep] = [rij_nr, rij_nr]
				rij_nr += 1
				vorige = groep
			self.namen[naam] = f"{ZIJDE_INP}$C${rij_nr}"
			ri[naam] = rij_nr
			self.invoer_groepen[groep][1] = rij_nr
			rij_nr += 1
		rij_nr += 1

		# EBITDA adjustments ledger: section, header, one row per item, total
		self.ledger = list(self.rij.get("LBO_Adjustments") or [])
		self.ledger_start = rij_nr
		self.ledger_eerste = rij_nr + 2
		rij_nr = self.ledger_eerste + max(len(self.ledger), 1)
		ri["ledger_total"] = rij_nr
		self.namen["Ledger_Total"] = f"{ZIJDE_INP}$C${rij_nr}"
		rij_nr += 2

		self.ai_blokken = {}
		for scenario in assumpties.MODEL_SCENARIOS:
			self.ai_blokken[scenario] = rij_nr
			rij_nr += 1
			for driver in assumpties.DRIVERS:
				ri[f"ai_{scenario}_{driver.sleutel}"] = rij_nr
				ri[f"ov_{scenario}_{driver.sleutel}"] = rij_nr + 1
				ri[f"u_{scenario}_{driver.sleutel}"] = rij_nr + 2
				rij_nr += 3
			rij_nr += 1
		self.inp_einde = rij_nr
		self._namen_kiezer()

	def _plan_model(self):
		rij_nr = HOOFD + 1
		self.r["model"]["jaar_nr"] = rij_nr + 1
		self.r["model"]["einde"] = rij_nr + 2
		self.r["model"]["fractie"] = rij_nr + 3
		rij_nr += 5
		self.actief_blok = rij_nr
		rij_nr += 1
		for driver in assumpties.DRIVERS:
			self.r["model"][f"a_{driver.sleutel}"] = rij_nr
			rij_nr += 1
		self.r["model"]["a_groei"] = rij_nr
		self.r["model"]["a_marge"] = rij_nr + 1
		rij_nr += 3

		self.model_specs = _rijen_model()
		self.model_start = rij_nr
		for spec in self.model_specs:
			if isinstance(spec, Sectie):
				rij_nr += 1
				spec_rij = rij_nr
				rij_nr += 1
				self.r["model"][f"sectie_{spec.titel}"] = spec_rij
			else:
				self.r["model"][spec.sleutel] = rij_nr
				rij_nr += 1
		self.model_einde = rij_nr

	def _plan_lbo(self):
		rij_nr = HOOFD + 1
		self.brug = _enkelvoudig_lbo(self.rij)
		self.brug_start = rij_nr
		rij_nr += 1
		for sleutel, naam, *_ in self.brug:
			self.r["lbo"][f"{sleutel}_rij"] = rij_nr
			self.namen[naam] = f"{ZIJDE_LBO}$C${rij_nr}"
			rij_nr += 1
		rij_nr += 1
		self.su = _bronnen_gebruik()
		self.su_start = rij_nr
		rij_nr += 1
		for sleutel, naam, *_ in self.su:
			self.r["lbo"][f"{sleutel}_rij"] = rij_nr
			self.namen[naam] = f"{ZIJDE_LBO}$C${rij_nr}"
			rij_nr += 1

		self.lbo_specs = _rijen_lbo()
		for spec in self.lbo_specs:
			if isinstance(spec, Sectie):
				rij_nr += 1
				self.r["lbo"][f"sectie_{spec.titel}"] = rij_nr
				rij_nr += 1
			else:
				self.r["lbo"][spec.sleutel] = rij_nr
				rij_nr += 1
		rij_nr += 1
		self.exit_start = rij_nr
		rij_nr += 1
		for sleutel in (
			"x_ebitda", "x_mult", "x_ev", "x_nd", "x_equity", "x_lev", "x_duration", "x_dates", "x_flows", "x_irr", "x_moic",
			"x_covenants", "x_peak_lev", "x_min_dscr",
		):
			self.r["lbo"][sleutel] = rij_nr
			rij_nr += 1
		rij_nr += 1
		self.structuur_start = rij_nr
		rij_nr += 1
		for sleutel in STRUCTUUR_RIJEN:
			self.r["lbo"][sleutel] = rij_nr
			rij_nr += 1
		rij_nr += 1
		self.vc_start = rij_nr
		rij_nr += 2  # section and column headers
		for sleutel in VC_RIJEN:
			self.r["lbo"][sleutel] = rij_nr
			rij_nr += 1
		self.grafiek_rij = rij_nr + 1
		rij_nr += GRAFIEK_RIJEN
		self.lbo_einde = rij_nr

	# ------------------------------------------------------------------ cell helpers
	def _zet(self, ws, rij, kolom, waarde, fmt=None, soort=None, vet=False):
		"""Writes a cell. Blue input, black formula, green link: decided by the content."""
		if waarde is None:
			return None
		cel = ws.cell(row=rij, column=kolom, value=waarde)
		if soort is None:
			if isinstance(waarde, str) and waarde.startswith("="):
				naam = PURE_NAAM.match(waarde)
				thuis = self.namen.get(naam.group(1), "") if naam else ""
				andere_tab = bool(thuis) and not thuis.startswith("'" + ws.title + "'!")
				soort = "link" if PURE_LINK.match(waarde) or andere_tab else "formule"
			else:
				soort = "invoer"
		kleur = {"invoer": stijl.BLAUW, "formule": stijl.ZWART, "link": stijl.GROEN, "tekst": stijl.ZWART}[soort]
		cel.font = stijl.lettertype(kleur, vet=vet)
		if fmt:
			cel.number_format = fmt
		if soort != "tekst":
			cel.alignment = Alignment(horizontal="right", vertical="center")
		return cel

	def _label(self, ws, rij, tekst, eenheid=None, vet=False):
		cel = ws.cell(row=rij, column=1, value=tekst)
		cel.font = stijl.lettertype(vet=vet)
		cel.alignment = Alignment(vertical="center")
		if eenheid:
			ws.cell(row=rij, column=2, value=eenheid).font = stijl.lettertype(cursief=True)

	def _sectie(self, ws, rij, titel, tot=None):
		for kolom in range(1, (tot or self.kol.laatste_jaar) + 1):
			stijl.sectiekop(ws.cell(row=rij, column=kolom))
		ws.cell(row=rij, column=1, value=titel)

	def _rij_stijl(self, ws, rij, soort, tot=None):
		if soort == "normaal":
			return
		rand = stijl.RAND_SUBTOTAAL if soort == "subtotaal" else stijl.RAND_EINDTOTAAL
		for kolom in range(1, (tot or self.kol.laatste_jaar) + 1):
			huidig = ws.cell(row=rij, column=kolom)
			huidig.border = rand
			if huidig.value is not None:
				huidig.font = stijl.lettertype(huidig.font.color.rgb[-6:], vet=True)

	def _grijs(self, ws, rij):
		for kolom in self.kol.hist:
			ws.cell(row=rij, column=kolom).fill = stijl.VUL_ACTUAL

	def _ctx(self, blad, kolom, jaar=0):
		return Ctx(self.kol, self.r, blad, kolom, jaar)

	def _kop(self, ws, titel, blad, jaren=True):
		"""Title, checks row, LBO year and fiscal year: the same on every tab (the summary has no year rows)."""
		tot = self.kol.laatste_jaar
		for kolom in range(1, (self.kol.overrides if blad in ("model", "inp") else tot) + 1):
			stijl.sectiekop(ws.cell(row=1, column=kolom))
		ws.cell(row=1, column=1, value=f"{titel}: {self.rij['Bedrijfsnaam']}   ({labels.UNITS_NOTE})")

		eerste = get_column_letter(self.kol.hist[0])
		laatste = get_column_letter(tot)
		rm = self.r["model"]
		tol = "Check_Tolerance"
		checks = [
			(labels.TEST_BALANCE[0], f'MAX({ZIJDE_MODEL}{eerste}{rm["bs_check"]}:{laatste}{rm["bs_check"]})<{tol}'),
			(labels.TEST_CASH[0], f'MAX({ZIJDE_MODEL}{eerste}{rm["check_cash"]}:{laatste}{rm["check_cash"]})<{tol}'),
			(labels.TEST_DEBT[0], f'MAX({ZIJDE_MODEL}{eerste}{rm["check_debt"]}:{laatste}{rm["check_debt"]})<{tol}'),
			(labels.TEST_SOURCES[0], f"SU_Check<{tol}"),
		]
		ws.cell(row=2, column=1, value=labels.CHECKS_TOTAL).font = stijl.lettertype(vet=True)
		cellen = []
		for index, (label, test) in enumerate(checks):
			kolom = 3 + 2 * index
			ws.cell(row=2, column=kolom, value=label).font = stijl.lettertype(grootte=8)
			ws.cell(row=2, column=kolom).alignment = Alignment(wrap_text=True, vertical="center")
			cel = ws.cell(row=2, column=kolom + 1, value=f'=IF({test},"{labels.CHECK_OK}","{labels.CHECK_ERROR}")')
			cel.font = stijl.lettertype()
			cel.alignment = Alignment(horizontal="center", vertical="center")
			cellen.append(cel.coordinate)
		# The total sits in the frozen column, so it stays visible while scrolling
		totaal = ws.cell(
			row=2,
			column=2,
			value='=IF(AND(' + ",".join(f'{cel}="{labels.CHECK_OK}"' for cel in cellen) + f'),"{labels.CHECK_OK}","{labels.CHECK_ERROR}")',
		)
		totaal.font = stijl.lettertype(vet=True)
		totaal.alignment = Alignment(horizontal="center", vertical="center")
		cellen.append(totaal.coordinate)
		self.checks_totaal = totaal.coordinate
		groen = stijl.PatternFill("solid", bgColor=stijl.VULLING_OK)
		rood = stijl.PatternFill("solid", bgColor=stijl.VULLING_FOUT)
		for cel in cellen:
			ws.conditional_formatting.add(cel, CellIsRule(operator="equal", formula=[f'"{labels.CHECK_OK}"'], fill=groen, font=stijl.lettertype(stijl.GROEN, vet=True)))
			ws.conditional_formatting.add(cel, CellIsRule(operator="notEqual", formula=[f'"{labels.CHECK_OK}"'], fill=rood, font=stijl.lettertype(stijl.ROOD, vet=True)))
		ws.row_dimensions[2].height = 26
		if jaren:
			self._jaarkoppen(ws, 3)

		ws.sheet_view.showGridLines = False
		ws.freeze_panes = ws.cell(row=HOOFD + 1 if jaren else 3, column=2 if jaren else 1)
		ws.column_dimensions["A"].width = 52
		ws.column_dimensions["B"].width = 7
		for kolom_nr in self.kol.alle:
			ws.column_dimensions[get_column_letter(kolom_nr)].width = 13

	def _jaarkoppen(self, ws, rij):
		"""Two header rows: LBO year and fiscal year."""
		ws.cell(row=rij, column=1, value=labels.HEADER_LBO_YEAR).font = stijl.lettertype(vet=True)
		ws.cell(row=rij + 1, column=1, value=labels.HEADER_FISCAL_YEAR).font = stijl.lettertype(vet=True)
		for index, kolom_nr in enumerate(self.kol.hist):
			ws.cell(row=rij, column=kolom_nr, value=labels.HEADER_ACTUAL)
			ws.cell(row=rij + 1, column=kolom_nr, value=self.historiek[index]["Label"])
		ws.cell(row=rij, column=self.kol.closing, value="Year 0")
		ws.cell(row=rij + 1, column=self.kol.closing, value=labels.LABEL_CLOSING)
		for jaar, kolom_nr in enumerate(self.kol.jaren, start=1):
			ws.cell(row=rij, column=kolom_nr, value=f"Year {jaar}")
			ws.cell(row=rij + 1, column=kolom_nr, value=self.rij["LBO_Jaren"][jaar]["Label"])
		for rij_nr in (rij, rij + 1):
			for kolom_nr in self.kol.alle:
				cel = ws.cell(row=rij_nr, column=kolom_nr)
				cel.font = stijl.lettertype(vet=True)
				cel.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
				if rij_nr == rij + 1:
					cel.border = stijl.RAND_SUBTOTAAL
			self._grijs(ws, rij_nr)

	def _voet(self, ws, rij):
		regels = [
			(labels.FOOTER_DATE, datetime.now().strftime("%Y-%m-%d %H:%M")),
			(labels.FOOTER_VERSION, config.MODEL_VERSIE),
			(labels.FOOTER_GEMINI, self.rij["Gebruikt_Model"] or "-"),
			(labels.FOOTER_SOURCE, self.rij["Bronbestand"]),
			(labels.FOOTER_RUN, self.rij.get("Run_Manifest", "-")),
		]
		for verschuiving, (label, waarde) in enumerate(regels):
			ws.cell(row=rij + verschuiving, column=1, value=label).font = stijl.lettertype(vet=True, grootte=8)
			ws.cell(row=rij + verschuiving, column=3, value=waarde).font = stijl.lettertype(grootte=8)

	def _schrijf_rijen(self, ws, specs, blad):
		for spec in specs:
			if isinstance(spec, Sectie):
				self._sectie(ws, self.r[blad][f"sectie_{spec.titel}"], spec.titel)
				continue
			nr = self.r[blad][spec.sleutel]
			self._label(ws, nr, spec.label or labels.ROW_LABELS[spec.sleutel], vet=spec.stijl != "normaal")
			for index, kolom in enumerate(self.kol.hist):
				waarde = None
				if spec.hist:
					waarde = spec.hist(self.historiek[index])
				elif spec.hist_f:
					waarde = spec.hist_f(self._ctx(blad, kolom))
				self._zet(ws, nr, kolom, waarde, spec.fmt)
			if spec.closing:
				self._zet(ws, nr, self.kol.closing, spec.closing(self._ctx(blad, self.kol.closing)), spec.fmt)
			if spec.jaar:
				for jaar, kolom in enumerate(self.kol.jaren, start=1):
					self._zet(ws, nr, kolom, spec.jaar(self._ctx(blad, kolom, jaar)), spec.fmt)
			self._grijs(ws, nr)
			self._rij_stijl(ws, nr, spec.stijl)
			if spec.rente:
				self._zet(ws, nr, 2, f"={spec.rente}", "0.00%" if spec.rente == "RCF_Commitment_Fee" else stijl.FMT_PCT)
			if spec.hulp:
				ws.row_dimensions[nr].collapsed = False
				ws.row_dimensions[nr].outlineLevel = 1
				ws.row_dimensions[nr].hidden = True
				ws.row_dimensions[nr + 1].collapsed = True

	# ------------------------------------------------------------------ assumption block
	def _driver_fmt(self, driver):
		return {"pct": stijl.FMT_PCT, "factor": stijl.FMT_INDEX, "dagen": stijl.FMT_DAGEN}[driver.eenheid]

	def _driver_waarde(self, driver, waarde):
		"""Percentages go into Excel as fractions (0.05), or the formulas would not work."""
		return waarde / 100 if driver.eenheid == "pct" else waarde

	def _schrijf_scenariokiezer(self, ws):
		nr = HOOFD + 1
		self._sectie(ws, nr, labels.SECTION_SCENARIO, self.kol.overrides)
		namen = [assumpties.scenario_label(scenario) for scenario in assumpties.MODEL_SCENARIOS]

		self._label(ws, self.scenario_rij, labels.SCENARIO_SELECT, vet=True)
		kiezer = ws.cell(row=self.scenario_rij, column=3, value=namen[0])
		kiezer.font = stijl.lettertype(stijl.BLAUW, vet=True)
		kiezer.fill = stijl.VUL_OVERRIDE
		kiezer.border = stijl.RAND_OVERRIDE
		kiezer.alignment = Alignment(horizontal="center")
		keuzelijst = DataValidation(type="list", formula1='"' + ",".join(namen) + '"', allow_blank=False)
		ws.add_data_validation(keuzelijst)
		keuzelijst.add(kiezer)
		lijst_rij = self.scenario_rij + 1
		self._label(ws, lijst_rij, labels.SCENARIO_LIST)
		for index, naam in enumerate(namen):
			self._zet(ws, lijst_rij, 3 + index, naam)

		index_rij = lijst_rij + 1
		self._label(ws, index_rij, labels.SCENARIO_INDEX)
		self._zet(ws, index_rij, 3, "=MATCH(Scenario,Scenario_List,0)", "0")

		telling = index_rij + 1
		self._label(ws, telling, labels.OVERRIDES_COUNT, vet=True)
		kolom = get_column_letter(self.kol.overrides)
		eerste = self.ai_blokken[assumpties.MODEL_SCENARIOS[0]]
		self._zet(ws, telling, 3, f"=SUM({kolom}{eerste}:{kolom}{self.inp_einde})", "0", vet=True)
		self.overrides_cel = f"C{telling}"

		legenda = telling + 1
		self._label(ws, legenda, labels.LEGEND, vet=True)
		ws.cell(row=legenda, column=3, value=labels.LEGEND_INPUT).font = stijl.lettertype(stijl.BLAUW)
		ws.cell(row=legenda + 1, column=3, value=labels.LEGEND_FORMULA).font = stijl.lettertype()
		ws.cell(row=legenda + 2, column=3, value=labels.LEGEND_LINK).font = stijl.lettertype(stijl.GROEN)
		cel = ws.cell(row=legenda + 3, column=3, value=labels.LEGEND_OVERRIDE)
		cel.font = stijl.lettertype(stijl.BLAUW)
		for kolom in range(3, 9):
			ws.cell(row=legenda + 3, column=kolom).fill = stijl.VUL_OVERRIDE
		ws.cell(row=legenda + 4, column=3, value=labels.LEGEND_GROUPS).font = stijl.lettertype(cursief=True)

	def _namen_kiezer(self):
		lijst_rij = self.scenario_rij + 1
		laatste = get_column_letter(2 + len(assumpties.MODEL_SCENARIOS))
		self.namen["Scenario"] = f"{ZIJDE_INP}$C${self.scenario_rij}"
		self.namen["Scenario_List"] = f"{ZIJDE_INP}$C${lijst_rij}:${laatste}${lijst_rij}"
		self.namen["Scenario_Index"] = f"{ZIJDE_INP}$C${lijst_rij + 1}"
		self.namen["Overrides_Count"] = f"{ZIJDE_INP}$C${lijst_rij + 2}"

	def _schrijf_tijdlijn(self, ws):
		rm = self.r["model"]
		self._sectie(ws, rm["jaar_nr"] - 1, labels.SECTION_TIMELINE, self.kol.overrides)
		self._label(ws, rm["jaar_nr"], labels.ROW_LABELS["jaar_nr"])
		self._label(ws, rm["einde"], labels.ROW_LABELS["einde"])
		self._label(ws, rm["fractie"], labels.ROW_LABELS["fractie"])
		self._zet(ws, rm["einde"], self.kol.closing, datetime.fromisoformat(self.rij["LBO_Closing_Datum"]), stijl.FMT_DATUM)
		for jaar, kolom in enumerate(self.kol.jaren, start=1):
			periode = self.rij["LBO_Jaren"][jaar]
			self._zet(ws, rm["jaar_nr"], kolom, jaar, "0")
			self._zet(ws, rm["einde"], kolom, datetime.fromisoformat(periode["Einde"]), stijl.FMT_DATUM)
			self._zet(ws, rm["fractie"], kolom, periode["Fractie"], "0.000")
		for sleutel in ("jaar_nr", "einde", "fractie"):
			self._grijs(ws, rm[sleutel])

	def _schrijf_tekstkolommen(self, ws, nr, teksten):
		for kolom, tekst in zip((self.kol.rationale, self.kol.source, self.kol.confidence, self.kol.flag), teksten):
			cel = ws.cell(row=nr, column=kolom, value=tekst or None)
			cel.font = stijl.lettertype(stijl.BLAUW, grootte=8)
			cel.alignment = Alignment(wrap_text=False, vertical="center")

	def _schrijf_ai_blokken(self, ws):
		"""Per scenario and driver: AI proposal and override (grouped, collapsed), then the used value."""
		rm = self.r["inp"]
		for scenario in assumpties.MODEL_SCENARIOS:
			naam = assumpties.scenario_label(scenario)
			rij_ai = labels.ROW_RULE_BASED if assumpties.is_screening(scenario) else labels.ROW_AI
			kop = self.ai_blokken[scenario]
			self._sectie(ws, kop, labels.SECTION_AI.format(scenario=naam.upper()), self.kol.overrides)
			for kolom, tekst in (
				(self.kol.rationale, labels.HEADER_RATIONALE),
				(self.kol.source, labels.HEADER_SOURCE),
				(self.kol.confidence, labels.HEADER_CONFIDENCE),
				(self.kol.flag, labels.HEADER_FLAG),
				(self.kol.overrides, labels.HEADER_OVERRIDES),
			):
				ws.cell(row=kop, column=kolom, value=tekst)

			for driver in assumpties.DRIVERS:
				voorstel = self.pack[scenario][driver.sleutel]
				fmt = self._driver_fmt(driver)
				ai_rij = rm[f"ai_{scenario}_{driver.sleutel}"]
				ov_rij = rm[f"ov_{scenario}_{driver.sleutel}"]
				used_rij = rm[f"u_{scenario}_{driver.sleutel}"]
				self._label(ws, ai_rij, rij_ai.format(driver=driver.label))
				self._label(ws, ov_rij, labels.ROW_OVERRIDE.format(driver=driver.label))
				self._label(ws, used_rij, labels.ROW_USED.format(driver=driver.label))
				for jaar, kolom in enumerate(self.kol.jaren):
					k = get_column_letter(kolom)
					self._zet(ws, ai_rij, kolom, self._driver_waarde(driver, voorstel["waarden"][jaar]), fmt)
					cel = ws.cell(row=ov_rij, column=kolom)
					cel.fill = stijl.VUL_OVERRIDE
					cel.border = stijl.RAND_OVERRIDE
					cel.font = stijl.lettertype(stijl.BLAUW)
					cel.number_format = fmt
					cel.alignment = Alignment(horizontal="right")
					self._zet(ws, used_rij, kolom, f"=IF(ISBLANK({k}{ov_rij}),{k}{ai_rij},{k}{ov_rij})", fmt)
				# The rationale sits on the visible 'Used' row, so it can be read with the block collapsed
				self._schrijf_tekstkolommen(
					ws, used_rij,
					(voorstel["rationale"], voorstel["source"], voorstel["confidence"], "; ".join(voorstel["vlaggen"])),
				)
				eerste = get_column_letter(self.kol.jaren[0])
				laatste = get_column_letter(self.kol.jaren[-1])
				self._zet(ws, used_rij, self.kol.overrides, f"=COUNTA({eerste}{ov_rij}:{laatste}{ov_rij})", "0")
				self.override_cellen.append(f"{get_column_letter(self.kol.overrides)}{used_rij}")
				for nr in (ai_rij, ov_rij, used_rij):
					self._grijs(ws, nr)
				for nr in (ai_rij, ov_rij):
					ws.row_dimensions[nr].outlineLevel = 1
					ws.row_dimensions[nr].hidden = True
				ws.row_dimensions[used_rij].collapsed = True

	def _schrijf_actief(self, ws):
		rm = self.r["model"]
		self._sectie(ws, self.actief_blok, labels.SECTION_ACTIVE, self.kol.overrides)
		for kolom, tekst in (
			(self.kol.rationale, labels.HEADER_RATIONALE),
			(self.kol.source, labels.HEADER_SOURCE),
			(self.kol.confidence, labels.HEADER_CONFIDENCE),
			(self.kol.flag, labels.HEADER_FLAG),
		):
			ws.cell(row=self.actief_blok, column=kolom, value=tekst)

		for driver in assumpties.DRIVERS:
			fmt = self._driver_fmt(driver)
			nr = rm[f"a_{driver.sleutel}"]
			self._label(ws, nr, driver.label)
			for index, kolom in enumerate(self.kol.hist):
				if driver.historiek:
					waarde = _waarde(self.historiek[index], driver.historiek)
					if waarde is not None:
						self._zet(ws, nr, kolom, self._driver_waarde(driver, waarde), fmt)
			ri = self.r["inp"]
			for kolom in self.kol.jaren:
				k = get_column_letter(kolom)
				keuzes = ",".join(
					f"{ZIJDE_INP}{k}{ri[f'u_{scenario}_{driver.sleutel}']}" for scenario in assumpties.MODEL_SCENARIOS
				)
				self._zet(ws, nr, kolom, f"=CHOOSE(Scenario_Index,{keuzes})", fmt)
			for kolom in (self.kol.rationale, self.kol.source, self.kol.confidence, self.kol.flag):
				k = get_column_letter(kolom)
				keuzes = ",".join(
					f"{ZIJDE_INP}{k}{ri[f'u_{scenario}_{driver.sleutel}']}" for scenario in assumpties.MODEL_SCENARIOS
				)
				cel = ws.cell(row=nr, column=kolom, value=f'=CHOOSE(Scenario_Index,{keuzes})&""')
				cel.font = stijl.lettertype(grootte=8)
			self._grijs(ws, nr)

		nr = rm["a_groei"]
		self._label(ws, nr, labels.DRIVER_REVENUE_GROWTH)
		for index, kolom in enumerate(self.kol.hist):
			waarde = _waarde(self.historiek[index], "Omzetgroei_Pct")
			if waarde is not None:
				self._zet(ws, nr, kolom, waarde / 100, stijl.FMT_PCT)
		for kolom in self.kol.jaren:
			c = self._ctx("model", kolom)
			self._zet(ws, nr, kolom, f"=(1+{c.h('a_volumegroei')})*(1+{c.h('a_prijsgroei')})-1", stijl.FMT_PCT)
		self._grijs(ws, nr)

		nr = rm["a_marge"]
		self._label(ws, nr, labels.DRIVER_EBITDA_MARGIN)
		for kolom in self.kol.hist + self.kol.jaren:
			c = self._ctx("model", kolom)
			self._zet(ws, nr, kolom, f'=IF({c.h("rev")}=0,"",{c.h("ebitda")}/{c.h("rev")})', stijl.FMT_PCT)
		self._grijs(ws, nr)

	# ------------------------------------------------------------------ tabs
	def _tekstbreedtes(self, ws):
		for kolom in (self.kol.rationale, self.kol.source):
			ws.column_dimensions[get_column_letter(kolom)].width = 60
		ws.column_dimensions[get_column_letter(self.kol.confidence)].width = 10
		ws.column_dimensions[get_column_letter(self.kol.flag)].width = 60
		ws.column_dimensions[get_column_letter(self.kol.overrides)].width = 9

	def schrijf_inputs(self):
		ws = self.ws_inp
		self._kop(ws, labels.TITLE_INPUTS, "inp")
		self._schrijf_scenariokiezer(ws)
		self._schrijf_transactie(ws)
		self._schrijf_ledger(ws)
		self._schrijf_ai_blokken(ws)
		self._voet(ws, self.inp_einde + 1)
		self._tekstbreedtes(ws)
		ws.sheet_properties.outlinePr.summaryBelow = True  # the [+] sits on the 'Used' row below its group

	def _schrijf_transactie(self, ws):
		ri = self.r["inp"]
		self._sectie(ws, self.invoer_start, labels.SECTION_INPUTS)
		for groep, (kop, laatste) in self.invoer_groepen.items():
			cel = ws.cell(row=kop, column=1, value=labels.INPUT_GROUPS[groep])
			cel.font = stijl.lettertype(vet=True, onderstreept=True)
			if groep in INGEKLAPTE_GROEPEN:
				for nr in range(kop + 1, laatste + 1):
					ws.row_dimensions[nr].outlineLevel = 1
					ws.row_dimensions[nr].hidden = True
				ws.row_dimensions[laatste + 1].collapsed = True
		for _, naam, waarde, fmt in self.invoer:
			nr = ri[naam]
			self._label(ws, nr, labels.INPUT_LABELS[naam])
			self._zet(ws, nr, 3, waarde, fmt)
		notitie = ws.cell(
			row=ri["Senior_Rate"], column=4, value=labels.SENIOR_MARKET_NOTE.format(name=self.rij.get("Senior_Type", "-"))
		)
		notitie.font = stijl.lettertype(cursief=True, grootte=8)

	def schrijf_model(self):
		ws = self.ws_model
		self._kop(ws, labels.TITLE_MODEL, "model")
		self._schrijf_tijdlijn(ws)
		self._schrijf_actief(ws)
		self._schrijf_rijen(ws, self.model_specs, "model")
		self._voet(ws, self.model_einde + 1)
		self._tekstbreedtes(ws)

	def _enkelvoudig(self, ws, specs, titel, start):
		self._sectie(ws, start, titel)
		for sleutel, naam, soort, inhoud, fmt, opmaak in specs:
			nr = self.r["lbo"][f"{sleutel}_rij"]
			self._label(ws, nr, labels.ROW_LABELS[sleutel], vet=opmaak != "normaal")
			c = self._ctx("lbo", 3)
			self._zet(ws, nr, 3, inhoud(c) if soort == "f" else inhoud, fmt)
			self._rij_stijl(ws, nr, opmaak, 3)

	def _schrijf_ledger(self, ws):
		"""One row per proposed adjustment. The yellow switch (1/0) starts at the status in the ledger file."""
		self._sectie(ws, self.ledger_start, labels.SECTION_LEDGER)
		kop = self.ledger_start + 1
		for kolom, tekst in enumerate(labels.LEDGER_HEADERS, start=3):
			cel = ws.cell(row=kop, column=kolom, value=tekst)
			cel.font = stijl.lettertype(vet=True, grootte=8)
			cel.alignment = Alignment(horizontal="center", wrap_text=True)
		ws.row_dimensions[kop].height = 24
		factor = 12 / float(self.rij["Boekjaar_Maanden"])
		for index, item in enumerate(self.ledger):
			nr = self.ledger_eerste + index
			self._label(ws, nr, f"{item['id']} {labels.ADJUSTMENT_TYPES.get(item['categorie'], item['categorie'])} ({item['richting']})")
			self._zet(ws, nr, 3, item.get("bedrag"), stijl.FMT_BEDRAG)
			markt = ws.cell(row=nr, column=4, value=item.get("market_level"))
			self._zet(ws, nr, 5, 1 if item.get("bedrag_geverifieerd") else 0, "0")
			schakelaar = self._zet(ws, nr, 6, 1 if item.get("goedgekeurd") else 0, "0")
			for cel in (markt, schakelaar):
				cel.fill = stijl.VUL_OVERRIDE
				cel.border = stijl.RAND_OVERRIDE
				cel.font = stijl.lettertype(stijl.BLAUW)
				cel.number_format = stijl.FMT_BEDRAG if cel is markt else "0"
			basis = f"IF(ISBLANK(D{nr}),0,N(C{nr})-D{nr})" if item["categorie"] == normalisaties.CATEGORIE_MARKTNIVEAU else f"N(C{nr})"
			teken = "" if item.get("richting", "+") == "+" else "-"
			self._zet(ws, nr, 7, f"=F{nr}*E{nr}*{teken}{basis}*{factor!r}", stijl.FMT_BEDRAG)
			tekst = f"{item.get('omschrijving', '')} | {item.get('bron', '')} | p. {item.get('pagina') or '-'}, quote {item.get('citaat_status', '')}"
			cel = ws.cell(row=nr, column=8, value=tekst)
			cel.font = stijl.lettertype(grootte=8)
		if not self.ledger:
			ws.cell(row=self.ledger_eerste, column=1, value=labels.LEDGER_EMPTY).font = stijl.lettertype(cursief=True)
		totaal = self.r["inp"]["ledger_total"]
		self._label(ws, totaal, labels.LEDGER_TOTAL, vet=True)
		laatste = self.ledger_eerste + max(len(self.ledger), 1) - 1
		self._zet(ws, totaal, 3, f"=SUM(G{self.ledger_eerste}:G{laatste})", stijl.FMT_BEDRAG, vet=True)
		self._rij_stijl(ws, totaal, "subtotaal", 3)

	def schrijf_lbo(self):
		ws = self.ws_lbo
		self._kop(ws, labels.TITLE_LBO, "lbo")
		self._enkelvoudig(ws, self.brug, labels.SECTION_BRIDGE, self.brug_start)
		self._enkelvoudig(ws, self.su, labels.SECTION_SU, self.su_start)
		self._schrijf_rijen(ws, self.lbo_specs, "lbo")
		self._schrijf_exit(ws)
		self._voet(ws, self.lbo_einde + 1)

	def _schrijf_exit(self, ws):
		rl = self.r["lbo"]
		self._sectie(ws, self.exit_start, labels.SECTION_EXIT)
		k5 = get_column_letter(self.kol.laatste_jaar)
		eerste = get_column_letter(self.kol.closing)
		fractie = f"{ZIJDE_MODEL}{k5}{self.r['model']['fractie']}"
		regels = [
			("x_ebitda", f"={k5}{rl['w_ebitda']}/{fractie}", stijl.FMT_BEDRAG),
			("x_mult", "=Exit_Multiple", stijl.FMT_MULT),
			("x_ev", f"=MAX(C{rl['x_ebitda']},0)*C{rl['x_mult']}", stijl.FMT_BEDRAG),
			("x_nd", f"={k5}{rl['nd_val']}", stijl.FMT_BEDRAG),
			("x_equity", f"=C{rl['x_ev']}-C{rl['x_nd']}", stijl.FMT_BEDRAG),
			("x_lev", f'=IF(C{rl["x_ebitda"]}>0,C{rl["x_nd"]}/C{rl["x_ebitda"]},"")', stijl.FMT_MULT),
			(
				"x_duration",
				f"=SUM({ZIJDE_MODEL}{get_column_letter(self.kol.jaren[0])}{self.r['model']['fractie']}:{k5}{self.r['model']['fractie']})",
				stijl.FMT_INDEX,
			),
		]
		for sleutel, formule, fmt in regels:
			self._label(ws, rl[sleutel], labels.ROW_LABELS[sleutel])
			self._zet(ws, rl[sleutel], 3, formule, fmt)

		self._label(ws, rl["x_dates"], labels.ROW_LABELS["x_dates"])
		self._label(ws, rl["x_flows"], labels.ROW_LABELS["x_flows"])
		self._zet(ws, rl["x_dates"], self.kol.closing, f"={ZIJDE_MODEL}{eerste}{self.r['model']['einde']}", stijl.FMT_DATUM)
		self._zet(ws, rl["x_flows"], self.kol.closing, "=-Sponsor_Equity", stijl.FMT_BEDRAG)
		for jaar, kolom in enumerate(self.kol.jaren, start=1):
			k = get_column_letter(kolom)
			self._zet(ws, rl["x_dates"], kolom, f"={ZIJDE_MODEL}{k}{self.r['model']['einde']}", stijl.FMT_DATUM)
			exit_deel = f"+C{rl['x_equity']}" if kolom == self.kol.laatste_jaar else ""
			self._zet(ws, rl["x_flows"], kolom, f"={k}{rl['w_div']}{exit_deel}", stijl.FMT_BEDRAG)

		stromen = f"{eerste}{rl['x_flows']}:{k5}{rl['x_flows']}"
		datums = f"{eerste}{rl['x_dates']}:{k5}{rl['x_dates']}"
		met_stub = self.rij["LBO_Jaren"][1]["Fractie"] < 1
		rendement = f"XIRR({stromen},{datums})" if met_stub else f"IRR({stromen})"
		ok = f"AND(Sponsor_Equity>0,C{rl['x_equity']}>0)"
		dividenden = f"SUM({get_column_letter(self.kol.jaren[0])}{rl['w_div']}:{k5}{rl['w_div']})"
		self._label(ws, rl["x_irr"], labels.ROW_LABELS["x_irr"], vet=True)
		self._label(ws, rl["x_moic"], labels.ROW_LABELS["x_moic"], vet=True)
		self._zet(ws, rl["x_irr"], 3, f"=IF({ok},{rendement},-1)", stijl.FMT_PCT, vet=True)
		self._zet(
			ws, rl["x_moic"], 3, f"=IF({ok},(C{rl['x_equity']}+{dividenden})/Sponsor_Equity,0)", stijl.FMT_MULT, vet=True
		)
		self._rij_stijl(ws, rl["x_moic"], "eindtotaal", 3)

		jaren_k = f"{get_column_letter(self.kol.jaren[0])}"
		self._label(ws, rl["x_covenants"], labels.ROW_LABELS["x_covenants"])
		self._zet(
			ws, rl["x_covenants"], 3,
			f'=IF(COUNTIF({jaren_k}{rl["c_status"]}:{k5}{rl["c_status"]},"{labels.COVENANTS_BREACHED}")>0,"{labels.COVENANTS_BREACHED}","{labels.COVENANTS_OK}")',
			"@",
		)
		self._label(ws, rl["x_peak_lev"], labels.ROW_LABELS["x_peak_lev"])
		self._zet(ws, rl["x_peak_lev"], 3, f"=MAX({jaren_k}{rl['c_lev']}:{k5}{rl['c_lev']})", stijl.FMT_MULT)
		self._label(ws, rl["x_min_dscr"], labels.ROW_LABELS["x_min_dscr"])
		self._zet(ws, rl["x_min_dscr"], 3, f"=MIN({jaren_k}{rl['c_dscr']}:{k5}{rl['c_dscr']})", stijl.FMT_RATIO)
		self._schrijf_structuur(ws)
		self._schrijf_waardecreatie(ws)

	def _schrijf_structuur(self, ws):
		"""Debt capacity and ability-to-pay: Python results (bisection), plus one live covenant test."""
		rij, rl = self.rij, self.r["lbo"]
		self._sectie(ws, self.structuur_start, labels.SECTION_STRUCTURE)
		ws.cell(row=self.structuur_start, column=6, value=labels.STRUCTURE_NOTE)

		def getal(veld):
			waarde = rij.get(veld)
			return None if waarde is None or pd.isna(waarde) else float(waarde)

		regels = [
			("dc_multiple", getal("Debt_Capacity_Multiple"), stijl.FMT_MULT, rij.get("Debt_Capacity_Status", "")),
			("dc_eur", getal("Debt_Capacity_EUR"), stijl.FMT_BEDRAG, None),
			("dc_binding", rij.get("Debt_Capacity_Bindend") or "-", "@", None),
			("atp_senior", getal("ATP_Senior_Multiple"), stijl.FMT_MULT, None),
			("atp_multiple", getal("ATP_Max_Entry_Multiple"), stijl.FMT_MULT, rij.get("ATP_Status", "")),
			("atp_ev", getal("ATP_Max_EV"), stijl.FMT_BEDRAG, None),
			("atp_headroom", None if getal("ATP_Headroom_Pct") is None else getal("ATP_Headroom_Pct") / 100, stijl.FMT_PCT, None),
			("atp_equity", getal("ATP_Max_Equity_Price"), stijl.FMT_BEDRAG, None),
			("atp_ai_multiple", getal("ATP_AI_Max_Entry_Multiple"), stijl.FMT_MULT, rij.get("ATP_AI_Status", "")),
			(
				"atp_ai_headroom",
				None if getal("ATP_AI_Headroom_Pct") is None else getal("ATP_AI_Headroom_Pct") / 100,
				stijl.FMT_PCT,
				None,
			),
		]
		for sleutel, waarde, fmt, status in regels:
			self._label(ws, rl[sleutel], labels.ROW_LABELS[sleutel])
			if waarde is None:
				waarde = status or "-"
			self._zet(ws, rl[sleutel], 3, waarde, fmt, soort="invoer")
			if status and status != labels.ATP_OK:
				ws.cell(row=rl[sleutel], column=4, value=status).font = stijl.lettertype(cursief=True, grootte=8)

		# Live: does the structure in the inputs (with overrides) pass the bank tests in Screening Stress?
		k5 = get_column_letter(self.kol.laatste_jaar)
		eerste = get_column_letter(self.kol.jaren[0])
		cash = f"{ZIJDE_MODEL}{eerste}{self.r['model']['cash']}:{ZIJDE_MODEL}{k5}{self.r['model']['cash']}"
		naam = assumpties.scenario_label("screening_stress")
		test = (
			f'AND(C{rl["x_covenants"]}="{labels.COVENANTS_OK}",MIN({cash})>=Min_Cash-Check_Tolerance,'
			f'{k5}{rl["d_rcf"]}<=Check_Tolerance)'
		)
		self._label(ws, rl["dc_live"], labels.ROW_LABELS["dc_live"], vet=True)
		self._zet(
			ws, rl["dc_live"], 3,
			f'=IF(Scenario="{naam}",IF({test},"{labels.YES}","{labels.NO}"),"{labels.STRUCTURE_SELECT_STRESS}")',
			"@", vet=True,
		).alignment = Alignment(horizontal="left")

	# ------------------------------------------------------------------ executive summary
	def _paar(self, ws, nr, label, waarde, fmt, kolom=1, waarde_kolom=3, vet=False):
		"""A label and one value; on the right half the label sits in column E (merged to G), the value in H."""
		cel = ws.cell(row=nr, column=kolom, value=label)
		cel.font = stijl.lettertype(vet=vet)
		if kolom > 1:
			ws.merge_cells(start_row=nr, start_column=kolom, end_row=nr, end_column=waarde_kolom - 1)
		waarde_cel = self._zet(ws, nr, waarde_kolom, waarde, fmt, vet=vet)
		if fmt == "@" and kolom > 1:  # text on the right half runs to the last column
			ws.merge_cells(start_row=nr, start_column=waarde_kolom, end_row=nr, end_column=self.kol.laatste_jaar)
			waarde_cel.alignment = Alignment(horizontal="left", vertical="center")

	def _breed(self, ws, nr, kolom, tekst, tot=None, grootte=GROOTTE_KLEIN, cursief=False):
		"""Text merged to the last forecast column, wrapped; the row grows with the text."""
		tot = tot or self.kol.laatste_jaar
		tekst = str(tekst or "").strip() or "-"
		ws.merge_cells(start_row=nr, start_column=kolom, end_row=nr, end_column=tot)
		cel = ws.cell(row=nr, column=kolom, value=tekst)
		cel.font = stijl.lettertype(grootte=grootte, cursief=cursief)
		cel.alignment = Alignment(vertical="top", wrap_text=True)
		breedte = (tot - kolom + 1) * 13 * 1.2 * (10 / grootte)
		regels = sum(max(1, int(len(deel) / breedte) + 1) for deel in tekst.split("\n"))
		ws.row_dimensions[nr].height = max(13, 11.5 * regels + 2)

	def _schrijf_waardecreatie(self, ws):
		"""Value creation bridge from the sponsor equity at entry to exit equity plus dividends, live.

		EBITDA growth at the entry multiple, multiple expansion on the exit EBITDA, net debt reduction
		(debt raised at closing less exit net debt, after PIK and cash build), fees, dividends. The
		check row is zero by construction; the chart is a stacked bar with an invisible base series.
		"""
		rl = self.r["lbo"]
		k5 = get_column_letter(self.kol.laatste_jaar)
		eerste = get_column_letter(self.kol.jaren[0])
		self._sectie(ws, self.vc_start, labels.SECTION_VALUE_CREATION)
		kop = self.vc_start + 1
		for kolom, tekst in enumerate(labels.VC_HEADERS, start=3):
			cel = ws.cell(row=kop, column=kolom, value=tekst)
			cel.font = stijl.lettertype(vet=kolom == 3, grootte=8 if kolom > 3 else stijl.GROOTTE, cursief=kolom > 3)
			cel.alignment = Alignment(horizontal="right")
		ebitda_5 = f"MAX(C{rl['x_ebitda']},0)"
		stappen = [
			("vc_start", "=Sponsor_Equity"),
			("vc_growth", f"=({ebitda_5}-Entry_EBITDA)*Entry_Multiple"),
			("vc_multiple", f"={ebitda_5}*(C{rl['x_mult']}-Entry_Multiple)"),
			("vc_debt", f"=Senior_Amount+Vendor_Amount+RCF_At_Closing-C{rl['x_nd']}"),
			("vc_fees", "=-(Transaction_Fees+Financing_Fees)"),
			("vc_div", f"=SUM({eerste}{rl['w_div']}:{k5}{rl['w_div']})"),
		]
		for sleutel, formule in stappen:
			nr = rl[sleutel]
			self._label(ws, nr, labels.ROW_LABELS[sleutel], vet=sleutel == "vc_start")
			self._zet(ws, nr, 3, formule, stijl.FMT_BEDRAG, vet=sleutel == "vc_start")
		eind = rl["vc_end"]
		self._label(ws, eind, labels.ROW_LABELS["vc_end"], vet=True)
		self._zet(ws, eind, 3, f"=SUM(C{rl['vc_start']}:C{rl['vc_div']})", stijl.FMT_BEDRAG, vet=True)
		self._rij_stijl(ws, eind, "eindtotaal", 3)
		self._label(ws, rl["vc_check"], labels.ROW_LABELS["vc_check"])
		self._zet(ws, rl["vc_check"], 3, f"=C{eind}-(C{rl['x_equity']}+C{rl['vc_div']})", stijl.FMT_BEDRAG)

		# Chart helper columns D:G (base, total, increase, decrease): the base series is drawn without fill
		for sleutel in VC_RIJEN[:-1]:
			nr = rl[sleutel]
			if sleutel in ("vc_start", "vc_end"):
				waarden = ("=0", f"=MAX(C{nr},0)", "=0", "=0")
			else:
				voor = f"SUM(C${rl['vc_start']}:C{nr - 1})"
				na = f"SUM(C${rl['vc_start']}:C{nr})"
				waarden = (f"=MAX(0,MIN({voor},{na}))", "=0", f"=MAX(C{nr},0)", f"=MAX(-C{nr},0)")
			for kolom, formule in enumerate(waarden, start=4):
				cel = self._zet(ws, nr, kolom, formule, stijl.FMT_BEDRAG)
				cel.font = stijl.lettertype(grootte=8, cursief=True)
			kort = ws.cell(row=nr, column=8, value=labels.VC_SHORT[sleutel])
			kort.font = stijl.lettertype(grootte=8, cursief=True)
		self._waterval(ws)

	def _waterval(self, ws):
		rl = self.r["lbo"]
		eerste, laatste = rl["vc_start"], rl["vc_end"]
		grafiek = BarChart()
		grafiek.type = "col"
		grafiek.grouping = "stacked"
		grafiek.overlap = 100
		grafiek.gapWidth = 60
		grafiek.y_axis.title = labels.UNITS_NOTE
		grafiek.y_axis.numFmt = "#,##0,"
		grafiek.y_axis.majorGridlines = None
		grafiek.legend = None
		gegevens = Reference(ws, min_col=4, max_col=7, min_row=self.vc_start + 1, max_row=laatste)
		grafiek.add_data(gegevens, titles_from_data=True)
		grafiek.set_categories(Reference(ws, min_col=8, min_row=eerste, max_row=laatste))
		for reeks, kleur in zip(grafiek.series, (None, stijl.KOP_DONKER, "63BE7B", "F8696B")):
			if kleur is None:
				reeks.graphicalProperties.noFill = True
				reeks.graphicalProperties.line.noFill = True
			else:
				reeks.graphicalProperties.solidFill = kleur
				reeks.graphicalProperties.line.solidFill = kleur
		grafiek.width, grafiek.height = 24, 8
		ws.add_chart(grafiek, f"A{self.grafiek_rij}")

	def schrijf_samenvatting(self):
		"""The IC one-pager: verdict, live check, returns by case, structure, scorecard, risks, questions, trend."""
		ws = self.ws_samenvatting
		rij = self.rij
		rl = self.r["lbo"]
		lbo = lambda sleutel: f"={ZIJDE_LBO}C{rl[sleutel]}"  # noqa: E731
		self._kop(ws, labels.TITLE_SUMMARY, "samenvatting", jaren=False)
		ws.cell(
			row=3, column=1,
			value=labels.SUBTITLE_SUMMARY.format(
				number=rij["Ondernemingsnummer"],
				year=rij["Boekjaar"],
				schema=labels.SCHEMA_LABELS.get(rij["Schema_Type"], rij["Schema_Type"]),
				source=rij["LBO_Assumptie_Bron"],
			),
		).font = stijl.lettertype(cursief=True, grootte=8)
		status_snapshot = rij.get("LBO_Snapshot_Status", "-")
		for kolom, waarde in (
			(1, labels.SNAPSHOT_LABEL),
			(3, f"{rij.get('LBO_Snapshot_Naam') or '-'} ({rij.get('LBO_Snapshot_Datum') or '-'})"),
			(6, labels.SNAPSHOT_STATUS),
			(8, labels.SNAPSHOT_STATUS_LABELS.get(status_snapshot, status_snapshot)),
		):
			ws.cell(row=4, column=kolom, value=waarde).font = stijl.lettertype(grootte=8, vet=kolom in (1, 6))
		nr = 5

		# --- Verdict
		self._sectie(ws, nr, labels.SECTION_VERDICT)
		nr += 1
		self._label(ws, nr, labels.STATUS_LABEL, vet=True)
		ws.merge_cells(start_row=nr, start_column=3, end_row=nr, end_column=self.kol.laatste_jaar)
		status = ws.cell(row=nr, column=3, value=rij["LBO_Status"])
		stijl.status_kleur(status, rij["LBO_Status"])
		status.alignment = Alignment(horizontal="center", vertical="center")
		ws.row_dimensions[nr].height = 18
		nr += 1
		score = rij.get("Score")
		score = None if score is None or pd.isna(score) else round(float(score), 1)
		self._paar(ws, nr, labels.SUMMARY_SCORE, score if score is not None else "-", "0.0", vet=True)
		self._paar(ws, nr, labels.SUMMARY_COVENANT_BUFFER, (rij.get("Covenant_Buffer_Pct") or 0) / 100, stijl.FMT_PCT, kolom=5, waarde_kolom=8)
		nr += 1
		self._paar(ws, nr, labels.COLUMN_LABELS["Dealtype"], rij.get("Dealtype", "-"), "@")
		self._paar(ws, nr, labels.COLUMN_LABELS["Analyst_Case"], rij.get("Analyst_Case", "-"), "@", kolom=5, waarde_kolom=8)
		for kolom in (3, 8):
			ws.cell(row=nr, column=kolom).alignment = Alignment(horizontal="right")
		nr += 1
		if rij.get("Dealtype_Override"):  # a person decided the deal type: always visible, with the reason
			self._breed(ws, nr, 1, labels.SUMMARY_DEAL_OVERRIDE.format(note=rij["Dealtype_Toelichting"]), cursief=True, grootte=7)
			nr += 1

		# Live: does the active scenario (with overrides) still work?
		k5 = get_column_letter(self.kol.laatste_jaar)
		werkt = (
			f'AND({ZIJDE_LBO}C{rl["x_covenants"]}="{labels.COVENANTS_OK}",{ZIJDE_LBO}C{rl["x_irr"]}>=Target_IRR,'
			f"{ZIJDE_LBO}{k5}{rl['d_rcf']}<=Check_Tolerance)"
		)
		self._label(ws, nr, labels.ACTIVE_CASE, vet=True)
		ws.merge_cells(start_row=nr, start_column=3, end_row=nr, end_column=4)
		actief = self._zet(
			ws, nr, 3,
			f'=IF({self.checks_totaal}<>"{labels.CHECK_OK}","{labels.ACTIVE_ERROR}",'
			f'IF({werkt},"{labels.ACTIVE_WORKS}","{labels.ACTIVE_FAILS}"))',
			"@", vet=True,
		)
		actief.alignment = Alignment(horizontal="center", vertical="center")
		self.actief_cel = f"C{nr}"
		groen = stijl.PatternFill("solid", bgColor=stijl.VULLING_OK)
		rood = stijl.PatternFill("solid", bgColor=stijl.VULLING_FOUT)
		ws.conditional_formatting.add(
			self.actief_cel, CellIsRule(operator="equal", formula=[f'"{labels.ACTIVE_WORKS}"'], fill=groen, font=stijl.lettertype(stijl.GROEN, vet=True))
		)
		ws.conditional_formatting.add(
			self.actief_cel, CellIsRule(operator="notEqual", formula=[f'"{labels.ACTIVE_WORKS}"'], fill=rood, font=stijl.lettertype(stijl.ROOD, vet=True))
		)
		self._zet(ws, nr, 5, "=Scenario", "@").alignment = Alignment(horizontal="center")
		self._paar(ws, nr, labels.OVERRIDES_COUNT, "=Overrides_Count", "0", kolom=6, waarde_kolom=8)
		nr += 1
		self._breed(ws, nr, 3, labels.ACTIVE_NOTE, cursief=True, grootte=7)
		ws.row_dimensions[nr].height = 11
		nr += 1
		self._label(ws, nr, labels.SUMMARY_THESIS, vet=True)
		ws.cell(row=nr, column=1).alignment = Alignment(vertical="top")
		self._breed(ws, nr, 3, "\n".join(f"• {punt}" for punt in (rij.get("AI_Investment_Thesis") or [])))
		nr += 2

		# --- Returns: screening case vs analyst case, plus the live active column
		self._sectie(ws, nr, labels.SECTION_RETURNS)
		volgorde = [s for s in assumpties.MODEL_SCENARIOS if assumpties.is_screening(s)]
		volgorde += [s for s in assumpties.MODEL_SCENARIOS if not assumpties.is_screening(s)]
		for index, tekst in enumerate([labels.COLUMN_ACTIVE] + [assumpties.scenario_label(s) for s in volgorde]):
			cel = ws.cell(row=nr, column=3 + index, value=tekst)
			cel.alignment = Alignment(horizontal="right")
		nr += 1
		modellen = [rij["LBO_Scenarios"][scenario] for scenario in volgorde]
		eerste_jaar = get_column_letter(self.kol.jaren[0])
		rcf_rij = f"{ZIJDE_LBO}{eerste_jaar}{rl['d_rcf']}:{k5}{rl['d_rcf']}"
		metrieken = [
			("irr", lbo("x_irr"), lambda m: m["LBO_IRR_Exact_Pct"] / 100, stijl.FMT_PCT),
			("moic", lbo("x_moic"), lambda m: m["LBO_MoIC_Exact"], stijl.FMT_MULT),
			("x_ebitda", lbo("x_ebitda"), lambda m: m["LBO_EBITDA_Jaar5"], stijl.FMT_BEDRAG),
			("min_dscr", lbo("x_min_dscr"), lambda m: m["LBO_Laagste_DSCR"], stijl.FMT_RATIO),
			("peak_lev", lbo("x_peak_lev"), lambda m: m["LBO_Hoogste_Leverage"], stijl.FMT_MULT),
			("rcf_peak", f"=MAX({rcf_rij})", lambda m: m["LBO_RCF_Piek"], stijl.FMT_BEDRAG),
			("rcf_exit", f"={ZIJDE_LBO}{k5}{rl['d_rcf']}", lambda m: m["LBO_RCF_Eind"], stijl.FMT_BEDRAG),
		]
		for sleutel, live, ophalen, fmt in metrieken:
			self._label(ws, nr, labels.SUMMARY_LABELS[sleutel], vet=sleutel == "irr")
			self._zet(ws, nr, 3, live, fmt, vet=sleutel == "irr")
			for index, model in enumerate(modellen):
				self._zet(ws, nr, 4 + index, ophalen(model), fmt, vet=sleutel == "irr")
			nr += 1
		self._label(ws, nr, labels.SUMMARY_LABELS["covenants"])
		self._zet(ws, nr, 3, lbo("x_covenants"), "@")
		for index, model in enumerate(modellen):
			self._zet(ws, nr, 4 + index, model["LBO_Convenanten"].split(":")[0], "@")
		for kolom in range(3, 4 + len(modellen)):
			cel = ws.cell(row=nr, column=kolom)
			cel.font = stijl.lettertype(cel.font.color.rgb[-6:], grootte=8)
			cel.alignment = Alignment(horizontal="right", shrink_to_fit=True)
		for kolom in range(3, 4 + len(modellen)):
			ws.cell(row=nr, column=kolom).border = stijl.Border(bottom=stijl.DUN)
		nr += 1
		self._breed(ws, nr, 3, labels.RETURNS_NOTE, cursief=True, grootte=7)
		ws.row_dimensions[nr].height = 11
		nr += 2

		# --- Transaction and structure: left the price, right the financing (live)
		self._sectie(ws, nr, labels.SECTION_DEAL)
		nr += 1
		def getal(veld, deler=1):
			waarde = rij.get(veld)
			return "-" if waarde is None or pd.isna(waarde) else float(waarde) / deler
		links = [
			("entry_ebitda", lbo("entry_ebitda_rij"), stijl.FMT_BEDRAG),
			("entry_multiple", "=Entry_Multiple", stijl.FMT_MULT),
			("entry_ev", lbo("entry_ev_rij"), stijl.FMT_BEDRAG),
			("adj_nd", lbo("adj_nd_rij"), stijl.FMT_BEDRAG),
			("eq_price", lbo("eq_price_rij"), stijl.FMT_BEDRAG),
			("s_equity", lbo("s_equity_rij"), stijl.FMT_BEDRAG),
		]
		rechts = [
			("senior", "=Senior_Multiple", stijl.FMT_MULT),
			("senior_type", rij.get("Senior_Type", "-"), "@"),
			("dc", getal("Debt_Capacity_Multiple"), stijl.FMT_MULT),
			("atp", getal("ATP_Max_Entry_Multiple"), stijl.FMT_MULT),
			("headroom", getal("ATP_Headroom_Pct", 100), stijl.FMT_PCT),
			("x_lev", lbo("x_lev"), stijl.FMT_MULT),
		]
		for (sl_l, f_l, fmt_l), (sl_r, f_r, fmt_r) in zip(links, rechts):
			self._paar(ws, nr, labels.SUMMARY_LABELS[sl_l], f_l, fmt_l, vet=sl_l == "s_equity")
			self._paar(ws, nr, labels.SUMMARY_LABELS[sl_r], f_r, fmt_r, kolom=5, waarde_kolom=8)
			nr += 1
		nr += 1

		# --- Scorecard with data bars
		self._sectie(ws, nr, labels.SECTION_SUMMARY_SCORECARD)
		for kolom, tekst in ((3, labels.SCORE_HEADER_SCORE), (4, labels.SCORE_HEADER_WEIGHT), (5, labels.SCORE_HEADER_REASON)):
			ws.cell(row=nr, column=kolom, value=tekst).alignment = Alignment(horizontal="left" if kolom == 5 else "center")
		nr += 1
		eerste = nr
		for component in rij.get("Score_Componenten") or []:
			self._label(ws, nr, component["label"])
			self._zet(ws, nr, 3, round(component["score"], 1), "0", soort="invoer")
			self._zet(ws, nr, 4, component["gewicht"], "0%", soort="invoer").alignment = Alignment(horizontal="center")
			self._breed(ws, nr, 5, component["reden"], grootte=8)
			nr += 1
		if nr > eerste:
			ws.conditional_formatting.add(
				f"C{eerste}:C{nr - 1}",
				DataBarRule(start_type="num", start_value=0, end_type="num", end_value=100, color="5B9BD5", showValue=True),
			)
		nr += 1

		# --- Top risks and DD questions
		self._sectie(ws, nr, labels.SECTION_TOP_RISKS)
		nr += 1
		vlaggen = [vlag for vlag in (rij.get("Red_Flag_Lijst") or [])][:5]
		for vlag in vlaggen:
			self._label(ws, nr, labels.FLAG_CATEGORIES.get(vlag["categorie"], vlag["categorie"]))
			ws.cell(row=nr, column=1).alignment = Alignment(vertical="top")
			ernst = ws.cell(row=nr, column=3, value=labels.SEVERITIES.get(vlag["ernst"], vlag["ernst"]))
			ernst.font = stijl.lettertype(stijl.ERNST_KLEUR.get(vlag["ernst"], stijl.ZWART), vet=True, grootte=8)
			ernst.alignment = Alignment(horizontal="center", vertical="top")
			bron = ws.cell(row=nr, column=4, value=vlag["bron"])
			bron.font = stijl.lettertype(grootte=8, cursief=True)
			bron.alignment = Alignment(horizontal="center", vertical="top")
			self._breed(ws, nr, 5, vlag["tekst"], grootte=8)
			nr += 1
		if not vlaggen:
			ws.cell(row=nr, column=1, value=labels.NO_RISKS).font = stijl.lettertype(cursief=True)
			nr += 1
		nr += 1
		self._sectie(ws, nr, labels.SECTION_DD)
		nr += 1
		vragen = (rij.get("AI_DD_Vragen") or [])[:5]
		for index, vraag in enumerate(vragen, start=1):
			cel = ws.cell(row=nr, column=1, value=f"{index}. {vraag.get('gekoppeld_aan', '')}")
			cel.font = stijl.lettertype(grootte=8)
			cel.alignment = Alignment(vertical="top", wrap_text=True)
			self._breed(ws, nr, 3, vraag["vraag"], grootte=8)
			nr += 1
		if not vragen:
			ws.cell(row=nr, column=1, value=labels.NO_DD).font = stijl.lettertype(cursief=True)
			nr += 1
		nr += 1

		# --- Multi-year overview of the active scenario
		self._sectie(ws, nr, labels.SECTION_TREND)
		nr += 1
		self._jaarkoppen(ws, nr)
		nr += 2
		trend = [
			("rev", "model", stijl.FMT_BEDRAG),
			("a_groei", "model", stijl.FMT_PCT),
			("ebitda", "model", stijl.FMT_BEDRAG),
			("a_marge", "model", stijl.FMT_PCT),
			("w_fcf", "lbo", stijl.FMT_BEDRAG),
			("c_lev", "lbo", stijl.FMT_MULT),
			("c_dscr", "lbo", stijl.FMT_RATIO),
		]
		for sleutel, blad, fmt in trend:
			zijde = ZIJDE_MODEL if blad == "model" else ZIJDE_LBO
			rijen = self.r[blad]
			self._label(ws, nr, labels.ROW_LABELS[sleutel])
			for kolom in self.kol.alle:
				if kolom == self.kol.closing:
					continue
				bron = (self.ws_model if blad == "model" else self.ws_lbo).cell(row=rijen[sleutel], column=kolom)
				if bron.value is not None:
					self._zet(ws, nr, kolom, f"={zijde}{get_column_letter(kolom)}{rijen[sleutel]}", fmt)
			self._grijs(ws, nr)
			nr += 1
		self._voet(ws, nr + 1)
		self.samenvatting_einde = nr + 5
		ws.print_area = f"A1:{get_column_letter(self.kol.laatste_jaar)}{self.samenvatting_einde}"
		ws.sheet_properties.pageSetUpPr.fitToPage = True

	def schrijf_sensitiviteiten(self):
		"""Two IRR grids from Python (static), coloured around the target IRR, the base cell boxed."""
		ws = self.ws_sens
		self._kop(ws, labels.TITLE_SENSITIVITIES, "sens", jaren=False)
		cel = ws.cell(row=3, column=1, value=labels.SENSITIVITY_DISCLAIMER)
		cel.font = stijl.lettertype(stijl.ROOD, vet=True, cursief=True)
		ws.cell(row=4, column=1, value=labels.SENSITIVITY_LEGEND).font = stijl.lettertype(cursief=True, grootte=8)
		tabellen = sensitiviteit.analyseer(self.rij)
		if tabellen is None:
			ws.cell(row=6, column=1, value=labels.SENS_NONE).font = stijl.lettertype(vet=True)
			return
		nr = self._sens_tabel(
			ws, 6, labels.SECTION_SENS_MULTIPLES, tabellen["instap_exit"],
			labels.SENS_ENTRY, labels.SENS_EXIT, stijl.FMT_MULT, stijl.FMT_MULT,
		)
		self._sens_tabel(
			ws, nr + 1, labels.SECTION_SENS_EBITDA, tabellen["ebitda_senior"],
			labels.SENS_EBITDA, labels.SENS_SENIOR, '+0%;-0%;0%', stijl.FMT_MULT,
		)

	def _sens_tabel(self, ws, nr, titel, tabel, rij_label, kolom_label, rij_fmt, kolom_fmt):
		laatste = 3 + len(tabel.kolommen)
		self._sectie(ws, nr, titel, laatste)
		nr += 1
		kop = ws.cell(row=nr, column=1, value=f"{rij_label} \u2193   /   {kolom_label} \u2192")
		kop.font = stijl.lettertype(vet=True)
		for index, waarde in enumerate(tabel.kolommen):
			cel = self._zet(ws, nr, 4 + index, waarde, kolom_fmt, vet=True)
			cel.alignment = Alignment(horizontal="center")
			cel.border = stijl.Border(bottom=stijl.DUN)
		eerste = nr + 1
		midden = len(tabel.rijen) // 2, len(tabel.kolommen) // 2
		for i, rij_waarde in enumerate(tabel.rijen):
			nr += 1
			cel = self._zet(ws, nr, 3, rij_waarde, rij_fmt, vet=True)
			cel.alignment = Alignment(horizontal="center")
			cel.border = stijl.Border(right=stijl.DUN)
			for j, irr in enumerate(tabel.irr[i]):
				fmt = stijl.FMT_PCT + ('"\u2020"' if tabel.breuk[i][j] else "")
				cel = self._zet(ws, nr, 4 + j, "n.m." if irr is None else irr, fmt)
				cel.alignment = Alignment(horizontal="center")
				if (i, j) == midden:
					cel.border = stijl.RAND_BASIS
					cel.font = stijl.lettertype(stijl.BLAUW, vet=True)
					self.sens_basis.append(cel.coordinate)
		bereik = f"D{eerste}:{get_column_letter(laatste)}{nr}"
		doel = config.LBO_MIN_IRR_PCT / 100
		ws.conditional_formatting.add(
			bereik,
			ColorScaleRule(
				start_type="num", start_value=0, start_color="F8696B",
				mid_type="num", mid_value=doel, mid_color="FFEB84",
				end_type="num", end_value=2 * doel, end_color="63BE7B",
			),
		)
		return nr + 1

	def schrijf_risico(self):
		"""Risks & Adjustments: every red flag (filterable), the EBITDA ledger as read and the text blocks."""
		ws = self.ws_risico
		laatste = len(RISICO_BREEDTES)
		for kolom, breedte in enumerate(RISICO_BREEDTES, start=1):
			ws.column_dimensions[get_column_letter(kolom)].width = breedte
			stijl.sectiekop(ws.cell(row=1, column=kolom))
		ws.cell(row=1, column=1, value=f"{labels.TITLE_RISKS}: {self.rij['Bedrijfsnaam']}   ({labels.UNITS_NOTE})")
		ws.cell(row=2, column=1, value=labels.RISKS_NOTE).font = stijl.lettertype(cursief=True, grootte=8)
		ws.sheet_view.showGridLines = False
		ws.freeze_panes = "A3"

		# --- Red flags, most severe first, with a filter
		nr = 4
		self._sectie(ws, nr, labels.SECTION_ALL_FLAGS, laatste)
		nr += 1
		kop = nr
		self._tabelkop(ws, nr, labels.FLAG_HEADERS)
		vlaggen = list(self.rij.get("Red_Flag_Lijst") or [])
		for vlag in vlaggen:
			nr += 1
			waarden = (
				labels.SEVERITIES.get(vlag["ernst"], vlag["ernst"]),
				labels.FLAG_CATEGORIES.get(vlag["categorie"], vlag["categorie"]),
				vlag["bron"],
				labels.YES if vlag.get("telt", True) else labels.NO,
				vlag.get("pagina") or "-",
				vlag["tekst"],
			)
			for kolom, waarde in enumerate(waarden, start=1):
				cel = ws.cell(row=nr, column=kolom, value=waarde)
				cel.font = stijl.lettertype(
					stijl.ERNST_KLEUR.get(vlag["ernst"], stijl.ZWART) if kolom == 1 else stijl.ZWART, vet=kolom == 1, grootte=9
				)
				cel.alignment = Alignment(vertical="top", wrap_text=kolom == laatste, horizontal="left" if kolom in (2, 6) else "center")
				cel.border = stijl.Border(bottom=stijl.DUN_GRIJS)
			ws.row_dimensions[nr].height = max(13, 12 * (len(str(vlag["tekst"])) // 150 + 1))
		if not vlaggen:
			nr += 1
			ws.cell(row=nr, column=1, value=labels.NO_RISKS).font = stijl.lettertype(cursief=True)
		ws.auto_filter.ref = f"A{kop}:{get_column_letter(laatste)}{max(nr, kop + 1)}"
		nr += 2

		# --- EBITDA ledger, read from the inputs tab (the switches stay there)
		self._sectie(ws, nr, labels.SECTION_LEDGER_READ, laatste)
		nr += 1
		self._tabelkop(ws, nr, labels.LEDGER_READ_HEADERS)
		for index, item in enumerate(self.ledger):
			nr += 1
			bron = self.ledger_eerste + index
			ws.cell(row=nr, column=1, value=item["id"]).font = stijl.lettertype(vet=True, grootte=9)
			ws.cell(row=nr, column=2, value=labels.ADJUSTMENT_TYPES.get(item["categorie"], item["categorie"])).font = stijl.lettertype(grootte=9)
			self._zet(ws, nr, 3, f"={ZIJDE_INP}C{bron}", stijl.FMT_BEDRAG)
			self._zet(ws, nr, 4, f"={ZIJDE_INP}F{bron}", "0").alignment = Alignment(horizontal="center")
			self._zet(ws, nr, 5, f"={ZIJDE_INP}G{bron}", stijl.FMT_BEDRAG)
			tekst = (
				f"{item.get('omschrijving', '')} | {item.get('bron', '')} | p. {item.get('pagina') or '-'} | "
				f"quote {item.get('citaat_status', '')}"
			)
			cel = ws.cell(row=nr, column=6, value=tekst)
			cel.font = stijl.lettertype(grootte=9)
			cel.alignment = Alignment(wrap_text=True, vertical="top")
		if not self.ledger:
			nr += 1
			ws.cell(row=nr, column=1, value=labels.LEDGER_EMPTY).font = stijl.lettertype(cursief=True)
		nr += 1
		ws.cell(row=nr, column=1, value=labels.LEDGER_TOTAL).font = stijl.lettertype(vet=True)
		self._zet(ws, nr, 5, "=Ledger_Total", stijl.FMT_BEDRAG, vet=True)
		for kolom in range(1, laatste + 1):
			ws.cell(row=nr, column=kolom).border = stijl.RAND_SUBTOTAAL
		nr += 2

		# --- Text blocks: ownership, business model, auditor, normalisations, off-balance, covenants, definitions
		nr = self._schrijf_teksten(ws, nr, tekst_kolom=3, tot=laatste, label_tot=2, overslaan=("Red_Flags",))
		self._voet(ws, nr + 1)

	def _tabelkop(self, ws, nr, koppen):
		for kolom, tekst in enumerate(koppen, start=1):
			cel = ws.cell(row=nr, column=kolom, value=tekst)
			cel.font = stijl.lettertype(vet=True, grootte=9)
			cel.alignment = Alignment(horizontal="left" if kolom in (2, len(koppen)) else "center", vertical="center")
			cel.border = stijl.Border(bottom=stijl.DUN)
			cel.fill = stijl.VUL_ACTUAL

	def _schrijf_teksten(self, ws, nr, tekst_kolom=3, tot=None, label_tot=None, overslaan=()):
		rij = self.rij
		tot = tot or self.kol.laatste_jaar
		self._sectie(ws, nr, labels.SECTION_TEXT, tot)
		nr += 1
		thesis = "\n".join(f"\u2022 {punt}" for punt in (rij.get("AI_Investment_Thesis") or []))
		vragen = "\n".join(
			f"{index}. {vraag['vraag']} ({labels.DD_LINKED_TO}: {vraag['gekoppeld_aan']})"
			for index, vraag in enumerate(rij.get("AI_DD_Vragen") or [], start=1)
		)
		blokken = [
			(sleutel, tekst) for sleutel, tekst in (
			("Eigendom", rij.get("Eigendom", "")),
			("AI_Business_Model", rij.get("AI_Business_Model", "")),
			("AI_Investment_Thesis", thesis),
			("AI_DD_Vragen", vragen),
			("Commissaris_Oordeel", rij.get("Commissaris_Oordeel", "")),
			("Normalisatie_Toelichting", rij.get("Normalisatie_Toelichting", "")),
			("Normalisatie_Voorstellen", rij.get("Normalisatie_Voorstellen", "")),
			("Buitenbalans_Verplichtingen", rij.get("Buitenbalans_Verplichtingen", "")),
			("LBO_Convenanten", rij.get("LBO_Convenanten", "")),
			("LBO_Downside_Convenanten", rij.get("LBO_Downside_Convenanten", "")),
			("Red_Flags", rij.get("Red_Flags", "")),
			("Kwalitatief_LBO_Oordeel", rij.get("Kwalitatief_LBO_Oordeel", "")),
			) if sleutel not in overslaan
		]
		blokken = [(labels.COLUMN_LABELS[sleutel], tekst) for sleutel, tekst in blokken]
		for doel, definitie in config.NET_DEBT_DEFINITIES.items():
			blokken.append((f"{labels.SECTION_DEFINITIONS.title()}: {definitie['label']}", net_debt_formule(doel)))
		breedte_tekens = sum(
			(ws.column_dimensions[get_column_letter(kolom)].width or 13) for kolom in range(tekst_kolom, tot + 1)
		) * 1.15
		for label, tekst in blokken:
			tekst = str(tekst or "").strip() or "-"
			cel = ws.cell(row=nr, column=1, value=label)
			cel.font = stijl.lettertype(vet=True)
			cel.alignment = Alignment(vertical="top", wrap_text=True)
			if label_tot:
				ws.merge_cells(start_row=nr, start_column=1, end_row=nr, end_column=label_tot)
			ws.merge_cells(start_row=nr, start_column=tekst_kolom, end_row=nr, end_column=tot)
			cel = ws.cell(row=nr, column=tekst_kolom, value=tekst)
			cel.font = stijl.lettertype()
			cel.alignment = Alignment(vertical="top", wrap_text=True)
			regels = sum(max(1, int(len(deel) / breedte_tekens) + 1) for deel in tekst.split("\n"))
			ws.row_dimensions[nr].height = max(16, 14 * regels + 2)
			nr += 1
		return nr

	def schrijf_namen(self):
		for naam, adres in self.namen.items():
			self.wb.defined_names[naam] = DefinedName(naam, attr_text=adres)
		self.wb.calculation.fullCalcOnLoad = True

	def kaart(self):
		"""The addresses of the key cells, for the reconciliation test."""
		return {
			"rijen": self.r,
			"bladen": {"model": labels.TAB_MODEL, "lbo": labels.TAB_LBO, "inp": labels.TAB_INPUTS},
			"kolommen": {
				"jaren": [get_column_letter(kolom) for kolom in self.kol.jaren],
				"closing": get_column_letter(self.kol.closing),
			},
			"scenario_cel": f"C{self.scenario_rij}",
			"overrides_cel": self.overrides_cel,
			"actief_cel": self.actief_cel,
			"sens_basis": self.sens_basis,
			"checks_cel": self.checks_totaal,
		}


def bouw_werkboek(rij, historiek):
	"""Builds the full company workbook. Returns the workbook and the address map."""
	bouwer = Bouwer(rij, historiek)
	bouwer._plan_inputs()
	bouwer._plan_model()
	bouwer._plan_lbo()
	bouwer.schrijf_inputs()
	bouwer.schrijf_model()
	bouwer.schrijf_lbo()
	bouwer.schrijf_samenvatting()
	bouwer.schrijf_sensitiviteiten()
	bouwer.schrijf_risico()
	bouwer.schrijf_namen()
	for ws in (bouwer.ws_inp, bouwer.ws_model, bouwer.ws_lbo):
		stijl.afdruk(ws, rij["Bedrijfsnaam"])
	stijl.afdruk(bouwer.ws_risico, rij["Bedrijfsnaam"], titelrijen="1:2", titelkolommen=None)
	stijl.afdruk(bouwer.ws_sens, rij["Bedrijfsnaam"], titelrijen=None, titelkolommen=None, een_pagina=True)
	stijl.afdruk(bouwer.ws_samenvatting, rij["Bedrijfsnaam"], titelrijen=None, titelkolommen=None, een_pagina=True)
	return bouwer.wb, bouwer.kaart()


def bouw_lege_fiche(rij, historiek):
	"""A company without a calculable LBO: the message, the actuals and the text blocks."""
	bouwer = Bouwer(rij, historiek)
	ws = bouwer.ws_samenvatting
	for naam in (labels.TAB_INPUTS, labels.TAB_MODEL, labels.TAB_LBO, labels.TAB_SENSITIVITIES, labels.TAB_RISKS):
		del bouwer.wb[naam]
	ws.sheet_view.showGridLines = False
	ws.column_dimensions["A"].width = 52
	ws.column_dimensions["B"].width = 7
	for kolom in bouwer.kol.alle:
		ws.column_dimensions[get_column_letter(kolom)].width = 13
	for kolom in range(1, bouwer.kol.laatste_jaar + 1):
		stijl.sectiekop(ws.cell(row=1, column=kolom))
	ws.cell(row=1, column=1, value=f"{labels.TITLE_SUMMARY}: {rij['Bedrijfsnaam']}   ({labels.UNITS_NOTE})")

	status = ws.cell(row=2, column=1, value=rij["LBO_Status"])
	stijl.status_kleur(status, rij["LBO_Status"])
	ws.cell(row=3, column=1, value=labels.NO_PROJECTION.format(reason=rij["LBO_Convenanten"])).font = stijl.lettertype(vet=True)

	nr = 5
	for index, kolom in enumerate(bouwer.kol.hist):
		cel = ws.cell(row=nr, column=kolom, value=bouwer.historiek[index]["Label"])
		cel.font = stijl.lettertype(vet=True)
		cel.alignment = Alignment(horizontal="center")
		cel.fill = stijl.VUL_ACTUAL
	nr += 1
	for sleutel, veld in (
		("rev", "Omzet"), ("ebitda", "EBITDA"), ("ni", "Nettowinst"), ("cash", "Cash"), ("equity", "Eigen_Vermogen"),
	):
		bouwer._label(ws, nr, labels.ROW_LABELS[sleutel])
		for index, kolom in enumerate(bouwer.kol.hist):
			bouwer._zet(ws, nr, kolom, _waarde(bouwer.historiek[index], veld), stijl.FMT_BEDRAG)
			ws.cell(row=nr, column=kolom).fill = stijl.VUL_ACTUAL
		nr += 1
	nr = bouwer._schrijf_teksten(ws, nr + 1)
	bouwer._voet(ws, nr + 1)
	ws.freeze_panes = ws.cell(row=2, column=2)
	return bouwer.wb
