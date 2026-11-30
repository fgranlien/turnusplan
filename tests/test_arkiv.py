from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from turnus import plan_lager
from turnus.ansatte_lager import til_ansatt
from turnus.cpsat_generator import loes_med_cpsat, tilgjengelig
from turnus.generator import TurnusGenerator
from turnus.modeller import Ansatt, Skift, SkiftDef
from turnus.webgui import bevar_fra_ics, generer_json

DAG = SkiftDef("DAG", 7, 15)
KVELD = SkiftDef("KVELD", 15, 23)
NATT = SkiftDef("NATT", 23, 31, er_natt=True)

START = date(2025, 3, 3)


def radiograf(navn: str, modaliteter: set[str], **kwargs) -> Ansatt:
    return Ansatt(f"a_{navn}", navn, {"radiograf", *modaliteter}, **kwargs)


def behov_8t() -> dict:
    from turnus.demo_data import bygg_behov
    bemanning = {
        "DAG": {"radiograf": {"hverdag": 2, "helg": 1}},
        "KVELD": {"radiograf": {"hverdag": 1, "helg": 0}},
        "NATT": {"radiograf": {"hverdag": 1, "helg": 0}},
    }
    return bygg_behov(bemanning, [DAG, KVELD, NATT])


def ics_tekst() -> str:
    return "\n".join(
        [
            "BEGIN:VCALENDAR",
            "BEGIN:VEVENT",
            "UID:1",
            "SUMMARY:D",
            "DTSTART:20250303T070000",
            "DTEND:20250303T150000",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:2",
            "SUMMARY:K",
            "DTSTART:20250304T150000",
            "DTEND:20250304T230000",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:3",
            "SUMMARY:M",
            "DTSTART:20250305T090000",
            "DTEND:20250305T110000",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:4",
            "SUMMARY:D",
            "DTSTART:20250220T070000",
            "DTEND:20250220T150000",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )


class BevarIcsTest(unittest.TestCase):
    def test_mapping(self):
        defs = [DAG, KVELD, NATT]
        bevar, avvist = bevar_fra_ics(ics_tekst(), "Kari", defs, START, 14)
        self.assertEqual(
            bevar,
            [
                {"navn": "Kari", "dato": "2025-03-03", "skift": "DAG"},
                {"navn": "Kari", "dato": "2025-03-04", "skift": "KVELD"},
            ],
        )
        self.assertTrue(any("kort" in m for m in avvist))

    def test_kort_mote_og_utenfor_periode_hoppes_over(self):
        defs = [DAG, KVELD, NATT]
        bevar, _ = bevar_fra_ics(ics_tekst(), "Kari", defs, START, 14)
        datoer = {b["dato"] for b in bevar}
        self.assertNotIn("2025-03-05", datoer)
        self.assertNotIn("2025-02-20", datoer)


class BevarGenereringTest(unittest.TestCase):
    def test_greedy_bevart_vakt(self):
        ansatte = [radiograf("Rad1", {"R\u00f8ntgen"}), radiograf("Rad2", {"R\u00f8ntgen"}), radiograf("Rad3", {"R\u00f8ntgen"}), radiograf("Rad4", {"R\u00f8ntgen"}), radiograf("Rad5", {"R\u00f8ntgen"})]
        behov = behov_8t()
        defs = [DAG, KVELD, NATT]
        bevar = [("a_Rad2", Skift(START, DAG))]
        plan = TurnusGenerator(ansatte, behov, START, 7, defs, True, 40.0, None, None, 4, 2, 7, False, bevar).generer()
        self.assertIn(Skift(START, DAG), plan.tildelinger["a_Rad2"])

    @unittest.skipUnless(tilgjengelig(), "ortools er ikke installert")
    def test_cpsat_bevart_vakt(self):
        ansatte = [radiograf("Rad1", {"R\u00f8ntgen"}), radiograf("Rad2", {"R\u00f8ntgen"}), radiograf("Rad3", {"R\u00f8ntgen"}), radiograf("Rad4", {"R\u00f8ntgen"}), radiograf("Rad5", {"R\u00f8ntgen"})]
        behov = behov_8t()
        defs = [DAG, KVELD, NATT]
        bevar = [("a_Rad2", Skift(START, DAG))]
        los = loes_med_cpsat(ansatte, behov, START, 7, defs, 40.0, tidsbegrensning=25.0, bevar=bevar)
        self.assertIsNotNone(los)
        self.assertIn(Skift(START, DAG), los.tildelinger["a_Rad2"])


class HvaOmTest(unittest.TestCase):
    def _rader(self, navn: str, prosent: float = 100.0) -> dict:
        return {"navn": navn, "yrkesgruppe": "radiograf", "modaliteter": ["R\u00f8ntgen"], "stillingsprosent": prosent}

    def test_generer_med_overstyr(self):
        ansatte = [til_ansatt(self._rader("Sim1"), 0, set())[0], til_ansatt(self._rader("Sim2"), 1, set())[0], til_ansatt(self._rader("Sim3"), 2, set())[0], til_ansatt(self._rader("Sim4"), 3, set())[0], til_ansatt(self._rader("Sim5"), 4, set())[0]]
        resultat = generer_json(START, 7, False, None, 40.0, [DAG, KVELD, NATT], False, 4, "greedy", None, None, 2, 2, 4, True, ansatte_overstyr=ansatte)
        self.assertEqual(resultat["ansatte_kilde"], "simulering")
        navn = [a["navn"] for a in resultat["ansatte"]]
        self.assertEqual(navn, ["Sim1", "Sim2", "Sim3", "Sim4", "Sim5"])



class PlanArkivTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._gamle = plan_lager.MAPPE
        plan_lager.MAPPE = Path(self._tmp.name)

    def tearDown(self):
        plan_lager.MAPPE = self._gamle
        self._tmp.cleanup()

    def _resultat(self, navn_ansatt: str = "Kari") -> dict:
        return {
            "periode": {"start": "2025-03-03", "slutt": "2025-03-30"},
            "antall_ansatte": 5,
            "validering": [],
            "udekket": [],
            "motor": {"navn": "greedy"},
            "ansatte": [{"navn": navn_ansatt, "skift": 10, "timer": 75.0, "snitt_uke": 37.5, "natt": 2, "kveld": 3, "helg": 2}],
        }

    def test_lagre_les_slett(self):
        plan_lager.lagre("Forslag A", self._resultat(), {"motor": "greedy"})
        post = plan_lager.les("Forslag A")
        self.assertIsNotNone(post)
        self.assertEqual(post["navn"], "Forslag A")
        self.assertEqual(post["resultat"]["ansatte"][0]["navn"], "Kari")
        self.assertTrue(plan_lager.slett("Forslag A"))
        self.assertIsNone(plan_lager.les("Forslag A"))

    def test_les_alle_oppsummering(self):
        plan_lager.lagre("Forslag A", self._resultat())
        plan_lager.lagre("Forslag B", self._resultat("Per"))
        alle = plan_lager.les_alle()
        self.assertEqual(len(alle), 2)
        navn = {p["navn"] for p in alle}
        self.assertEqual(navn, {"Forslag A", "Forslag B"})
        for p in alle:
            self.assertEqual(p["motor"], "greedy")
            self.assertEqual(p["antall_ansatte"], 5)
            self.assertIn("lagret", p)

    def test_overskriv_samme_navn(self):
        plan_lager.lagre("Forslag A", self._resultat())
        plan_lager.lagre("Forslag A", self._resultat("Per"))
        alle = plan_lager.les_alle()
        self.assertEqual(len(alle), 1)
        self.assertEqual(plan_lager.les("Forslag A")["resultat"]["ansatte"][0]["navn"], "Per")

    def test_tomt_navn_feiler(self):
        with self.assertRaises(plan_lager.PlanFeil):
            plan_lager.lagre("  ", self._resultat())

    def test_ugyldig_resultat_feiler(self):
        with self.assertRaises(plan_lager.PlanFeil):
            plan_lager.lagre("Forslag X", {"tull": 1})

    def test_slett_ukjent(self):
        self.assertFalse(plan_lager.slett("FinnesIkke"))
