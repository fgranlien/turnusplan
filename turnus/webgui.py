from __future__ import annotations

import json
import socket
import threading
import urllib.parse
import webbrowser
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import VERSJON, ansatte_lager, forvalg_lager, llm_tolk, plan_lager, regler, skift_lager
from .demo_data import MODALITETER, bygg_ansatte, bygg_behov, standard_bemanning
from .ics_export import bygg_ics
from .modeller import SkiftDef
from .cpsat_generator import loes_med_cpsat, tilgjengelig as cpsat_tilgjengelig
from .generator import Plan, TurnusGenerator
from .ics_import import les_ics_tekst
from .modeller import Skift

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
UKEDAGER = ["man", "tir", "ons", "tor", "fre", "lør", "søn"]

_siste_eksport: dict[str, str] = {}
_siste_plan: dict | None = None

MAKS_KROPP = 5 * 1024 * 1024
_LOKALE_HOSTER = {"localhost", "127.0.0.1", "[::1]"}


def _host_navn(host: str) -> str:
    host = (host or "").strip().lower()
    if host.startswith("["):
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0]


def _helg_arg(verdi) -> int | None:
    if verdi is None or verdi == "":
        return None
    try:
        return max(0, min(12, int(verdi)))
    except (TypeError, ValueError):
        return None


def _maks_natter_arg(verdi) -> int:
    try:
        return max(1, min(6, int(verdi or 2)))
    except (TypeError, ValueError):
        return 2


def _maks_kvelder_arg(verdi) -> int:
    try:
        return max(1, min(6, int(verdi or 2)))
    except (TypeError, ValueError):
        return 2


def _maks_arbeidsdager_arg(verdi) -> int:
    try:
        return max(1, min(7, int(verdi or 4)))
    except (TypeError, ValueError):
        return 4


def _ansatte_fra_rader(rader) -> tuple[list, list[str]]:
    ansatte: list = []
    advarsler: list[str] = []
    brukte: set[str] = set()
    for i, rad in enumerate(rader):
        if not isinstance(rad, dict):
            raise ValueError(f"Ansatt nr. {i + 1}: ugyldig format")
        a, adv = ansatte_lager.til_ansatt(rad, i, brukte)
        ansatte.append(a)
        advarsler.extend(adv)
    if not ansatte:
        raise ValueError("Simuleringen trenger minst \u00e9n ansatt")
    regler.sett_helg_offsatter(ansatte)
    return ansatte, advarsler


def _bevar_par(bevar, ansatte, defs, start, antall_dager) -> tuple[list, list[str]]:
    par: list[tuple[str, Skift]] = []
    avvist: list[str] = []
    med_navn = {a.navn: a for a in ansatte}
    for b in bevar or []:
        navn = str(b.get("navn", "")).strip()
        dato_iso = str(b.get("dato", "")).strip()
        skift_navn = str(b.get("skift", "")).strip()
        try:
            dato = date.fromisoformat(dato_iso)
        except ValueError:
            avvist.append(f"Bevart vakt avvist: ugyldig dato '{dato_iso}'")
            continue
        if not (start <= dato < start + timedelta(days=antall_dager)):
            continue
        ansatt = med_navn.get(navn)
        skift_def = next((d for d in defs if d.navn == skift_navn), None)
        if ansatt is None or skift_def is None:
            avvist.append(f"Bevart vakt avvist: ukjent ansatt '{navn}' eller skift '{skift_navn}'")
            continue
        par.append((ansatt.id, Skift(dato, skift_def)))
    return par, avvist


def _narmeste_skift(vakt, defs):
    start_t = vakt.start.hour + vakt.start.minute / 60
    varighet_t = vakt.varighet.total_seconds() / 3600
    beste = None
    beste_poeng = None
    for sd in defs:
        poeng = abs(start_t - (sd.start_time % 24)) + 2.0 * abs(varighet_t - sd.varighet.total_seconds() / 3600)
        if (vakt.kategori == "NATT") != sd.er_natt:
            poeng += 10.0
        if beste_poeng is None or poeng < beste_poeng:
            beste, beste_poeng = sd, poeng
    if beste is None or beste_poeng >= 8.0:
        return None
    return beste


def bevar_fra_ics(tekst: str, ansattnavn: str, defs: list[SkiftDef], start: date, antall_dager: int) -> tuple[list[dict], list[str]]:
    vakter, merknader = les_ics_tekst(tekst)
    slutt = start + timedelta(days=antall_dager)
    bevar: list[dict] = []
    avvist = list(merknader)
    for v in vakter:
        if not (start <= v.dato < slutt):
            continue
        if v.varighet.total_seconds() < 3 * 3600:
            avvist.append(f"{v.etikett} {v.dato:%d.%m}: kort møte på {v.varighet.total_seconds() / 3600:.1f} t hoppes over")
            continue
        sd = _narmeste_skift(v, defs)
        if sd is None:
            avvist.append(f"{v.etikett} {v.dato:%d.%m}: fant ingen passende skifttype")
            continue
        bevar.append({"navn": ansattnavn, "dato": v.dato.isoformat(), "skift": sd.navn})
    return bevar, avvist


def generer_json(
    start: date,
    antall_dager: int,
    langvakter: bool,
    bemanning: dict | None = None,
    uke_time_norm: float = 40.0,
    skift_defs: list[SkiftDef] | None = None,
    rotasjon: bool = False,
    syklus_uker: int = 4,
    motor: str = "greedy",
    laaste: list[dict] | None = None,
    helg_hver_n: int | None = None,
    maks_natter: int = 2,
    maks_kvelder: int = 2,
    maks_arbeidsdager: int = 4,
    fri_etter_helg: bool = True,
    ansatte_overstyr: list | None = None,
    bevar_ics: list[dict] | None = None,
) -> dict:
    defs = skift_defs if skift_defs is not None else skift_lager.skift_defs_for(langvakter)
    bemanning_cfg = standard_bemanning(defs)
    for skift_navn, skift_komp in (bemanning or {}).items():
        if skift_navn not in bemanning_cfg or not isinstance(skift_komp, dict):
            continue
        for komp, verdier in skift_komp.items():
            if komp not in bemanning_cfg[skift_navn] or not isinstance(verdier, dict):
                continue
            bemanning_cfg[skift_navn][komp] = {
                "hverdag": max(0, min(12, int(verdier.get("hverdag", 0)))),
                "helg": max(0, min(12, int(verdier.get("helg", 0)))),
            }
    behov = bygg_behov(bemanning_cfg, defs)
    if ansatte_overstyr:
        ansatte = list(ansatte_overstyr)
        ansatte_kilde = "simulering"
    else:
        lagrede = ansatte_lager.les_lagrede()
        if lagrede:
            ansatte = lagrede
            ansatte_kilde = "lagret"
        else:
            ansatte = bygg_ansatte(behov, defs)
            ansatte_kilde = "demo"
    regler.sett_global_helgfrekvens(ansatte, helg_hver_n)
    regler.sett_helg_offsatter(ansatte)
    rotasjon_arg = (syklus_uker * 7, len(defs)) if rotasjon and syklus_uker > 0 else None
    laaste_par, laaste_avvist = _laaste_par(laaste, ansatte, defs, start, antall_dager)
    bevar_liste: list[dict] = []
    bevar_merknader: list[str] = []
    for ordning in bevar_ics or []:
        if not isinstance(ordning, dict):
            continue
        b, avv = bevar_fra_ics(
            str(ordning.get("tekst", "")), str(ordning.get("navn", "")).strip(), defs, start, antall_dager
        )
        bevar_liste.extend(b)
        bevar_merknader.extend(avv)
    bevar_par, bevar_avvist = _bevar_par(bevar_liste, ansatte, defs, start, antall_dager)
    motor_brukt = "greedy"
    motor_status = ""
    motor_tid = None
    motor_merknad = ""
    maks_natter_arg = max(1, min(6, int(maks_natter or 2)))
    maks_kvelder_arg = max(1, min(6, int(maks_kvelder or 2)))
    maks_arbeidsdager_arg = max(1, min(7, int(maks_arbeidsdager or 4)))
    fri_etter_helg_arg = bool(fri_etter_helg)
    if motor == "cpsat" and not rotasjon_arg:
        if not cpsat_tilgjengelig():
            motor_merknad = "ortools er ikke installert (pip3 install ortools) \u2013 bruker greedy."
        else:
            los = loes_med_cpsat(ansatte, behov, start, antall_dager, defs, uke_time_norm, laaste=laaste_par, maks_natter=maks_natter_arg, maks_kvelder=maks_kvelder_arg, maks_arbeidsdager=maks_arbeidsdager_arg, fri_etter_helg=fri_etter_helg_arg, bevar=bevar_par)
            if los is not None:
                motor_brukt = "cpsat"
                motor_status = los.status
                motor_tid = round(los.losningstid, 2)
                plan = Plan(los.tildelinger, los.udekket, los.laaste_feilet)
                laaste_avvist = list(laaste_avvist) + list(los.laaste_feilet)
            else:
                motor_merknad = "CP-SAT fant ingen gjennomf\u00f8rbar l\u00f8sning innen tidsbegrensningen \u2013 bruker greedy."
    elif motor == "cpsat" and rotasjon_arg:
        motor_merknad = "Rotasjonsrullering st\u00f8ttes forel\u00f8pig bare av greedy-motoren."
    if motor_brukt == "greedy":
        plan = TurnusGenerator(
            ansatte, behov, start, antall_dager, defs, True, uke_time_norm, rotasjon_arg, laaste_par,
            maks_natter_arg, maks_kvelder_arg, maks_arbeidsdager_arg, fri_etter_helg_arg, bevar_par,
        ).generer()
    global _siste_plan
    _siste_plan = {
        "tildelinger": plan.tildelinger,
        "udekket": plan.udekket,
        "ansatte": ansatte,
        "behov": behov,
        "bemanning": bemanning_cfg,
        "start": start,
        "antall_dager": antall_dager,
        "defs": defs,
        "uke_time_norm": uke_time_norm,
        "rotasjon_arg": rotasjon_arg,
        "ansatte_kilde": ansatte_kilde,
        "maks_natter": maks_natter_arg,
        "maks_kvelder": maks_kvelder_arg,
        "maks_arbeidsdager": maks_arbeidsdager_arg,
        "fri_etter_helg": fri_etter_helg_arg,
        "bevar_par": bevar_par,
    }
    motor_info = {"navn": motor_brukt, "status": motor_status, "tid": motor_tid, "merknad": motor_merknad}
    return _resultat_fra_plan(
        plan, ansatte, behov, bemanning_cfg, start, antall_dager, defs,
        uke_time_norm, rotasjon_arg, ansatte_kilde, motor_info=motor_info,
        laaste_avvist=laaste_avvist, maks_natter=maks_natter_arg, maks_kvelder=maks_kvelder_arg,
        maks_arbeidsdager=maks_arbeidsdager_arg, fri_etter_helg=fri_etter_helg_arg,
        bevar_par=bevar_par, bevar_merknader=bevar_merknader + bevar_avvist,
    )


def _laaste_par(laaste, ansatte, defs, start, antall_dager) -> tuple[list, list[str]]:
    par: list[tuple[str, Skift]] = []
    avvist: list[str] = []
    med_navn = {a.navn: a for a in ansatte}
    for l in laaste or []:
        navn = str(l.get("navn", "")).strip()
        dato_iso = str(l.get("dato", "")).strip()
        skift_navn = str(l.get("skift", "")).strip()
        try:
            dato = date.fromisoformat(dato_iso)
        except ValueError:
            avvist.append(f"L\u00e5st vakt avvist: ugyldig dato '{dato_iso}'")
            continue
        if not (start <= dato < start + timedelta(days=antall_dager)):
            avvist.append(f"L\u00e5st vakt avvist: {dato_iso} er utenfor perioden")
            continue
        ansatt = med_navn.get(navn)
        skift_def = next((d for d in defs if d.navn == skift_navn), None)
        if ansatt is None or skift_def is None:
            avvist.append(f"L\u00e5st vakt avvist: ukjent ansatt '{navn}' eller skift '{skift_navn}'")
            continue
        kategori = "helg" if dato.weekday() >= 5 else "hverdag"
        if kategori not in skift_def.dager:
            avvist.append(
                f"L\u00e5st vakt avvist: {skift_navn} g\u00e5r ikke p\u00e5 {dato_iso} "
                f"({'helg' if kategori == 'helg' else 'ukedag'})"
            )
            continue
        par.append((ansatt.id, Skift(dato, skift_def)))
    return par, avvist


def _dekningsforslag(kompetanse: str, skift_navn: str) -> str:
    if kompetanse == "fagradiograf":
        return (
            "Legg til en fagradiograf med passende hovedmodalitet i Ansatte-fanen, "
            "eller \u00f8k bemanningen for fagradiograf p\u00e5 dette skiftet."
        )
    if kompetanse in MODALITETER:
        return (
            f"Ingen tilgjengelig ansatt med {kompetanse}-kompetanse. Sjekk ferie/frav\u00e6r, "
            f"gi flere radiografer {kompetanse}-kompetanse, eller reduser bemanningen "
            f"for {kompetanse} p\u00e5 {skift_navn}."
        )
    return (
        f"F\u00e6rre ansatte med kompetansen '{kompetanse}' er tilgjengelige enn behovet. "
        f"Reduser bemanningen for {kompetanse} p\u00e5 {skift_navn}, eller sjekk ferie/frav\u00e6r."
    )


def _resultat_fra_plan(
    plan,
    ansatte,
    behov,
    bemanning_cfg,
    start,
    antall_dager,
    defs,
    uke_time_norm,
    rotasjon_arg,
    ansatte_kilde,
    udekket=None,
    motor_info=None,
    laaste_avvist=None,
    maks_natter=2,
    maks_kvelder=2,
    maks_arbeidsdager=4,
    fri_etter_helg=True,
    bevar_par=None,
    bevar_merknader=None,
):
    if udekket is None:
        udekket = plan.udekket
    if motor_info is None:
        motor_info = {"navn": "greedy", "status": "", "tid": None, "merknad": ""}
    med_id = {a.id: a for a in ansatte}

    koder_defs: dict[str, str] = {}
    for sd in defs:
        kode = sd.navn[0].upper()
        if kode in koder_defs.values():
            kode = sd.navn[:2].upper()
        if kode in koder_defs.values():
            kode = sd.navn[:2].upper() + str(sum(1 for k in koder_defs.values() if k.startswith(sd.navn[:2].upper())))
        koder_defs[sd.navn] = kode
    faste_klasser = {"D": "c-d", "K": "c-k", "N": "c-n", "M": "c-m"}
    ekstra_klasser = ["c-x0", "c-x1", "c-x2", "c-x3"]
    klasse_koder: dict[str, str] = {}
    ekstra_i = 0
    for kode in koder_defs.values():
        if kode in faste_klasser:
            klasse_koder[kode] = faste_klasser[kode]
        else:
            klasse_koder[kode] = ekstra_klasser[ekstra_i % len(ekstra_klasser)]
            ekstra_i += 1

    uke_start = start - timedelta(days=start.weekday())
    antall_uker = (antall_dager + start.weekday() + 6) // 7
    uker = [
        {
            "nr": u + 1,
            "iso": (uke_start + timedelta(days=7 * u)).isocalendar()[1],
            "start": (uke_start + timedelta(days=7 * u)).isoformat(),
        }
        for u in range(antall_uker)
    ]

    dager = []
    for i in range(antall_dager):
        dato = start + timedelta(days=i)
        kategori = "helg" if dato.weekday() >= 5 else "hverdag"
        skift_rader = []
        for skift_def in defs:
            if kategori not in skift_def.dager:
                continue
            skift = Skift(dato, skift_def)
            bemanning = [
                {
                    "navn": med_id[a_id].navn,
                    "yrkesgruppe": "fagradiograf" if "fagradiograf" in med_id[a_id].kompetanse else "radiograf",
                    "modaliteter": sorted(med_id[a_id].kompetanse & set(MODALITETER)),
                }
                for a_id, skift_liste in plan.tildelinger.items()
                if skift in skift_liste
            ]
            mangler = sum(1 for s, _ in plan.udekket if s == skift)
            skift_rader.append({"navn": skift_def.navn, "bemanning": bemanning, "mangler": mangler})
        dager.append(
            {"dato": dato.isoformat(), "ukedag": UKEDAGER[dato.weekday()], "skift": skift_rader}
        )

    ansatt_rader = []
    for idx_a, a in enumerate(ansatte):
        skift_liste = sorted(plan.tildelinger[a.id])
        skift_per_dag = {s.dato: s for s in skift_liste}
        uke_rader = []
        for u in range(antall_uker):
            ws = uke_start + timedelta(days=7 * u)
            uke_koder = []
            for d in range(7):
                dato = ws + timedelta(days=d)
                if start <= dato < start + timedelta(days=antall_dager):
                    s = skift_per_dag.get(dato)
                    uke_koder.append(koder_defs[s.type.navn] if s else "")
                else:
                    uke_koder.append(None)
            timer = sum(
                s.varighet.total_seconds() / 3600
                for s in skift_liste
                if ws <= s.dato < ws + timedelta(days=7)
            )
            uke_rader.append({"timer": round(timer, 1), "skift": uke_koder})
        total_timer = sum(s.varighet.total_seconds() / 3600 for s in skift_liste)
        ansatt_rader.append(
            {
                "navn": a.navn,
                "yrkesgruppe": "fagradiograf" if "fagradiograf" in a.kompetanse else "radiograf",
                "modaliteter": sorted(a.kompetanse & set(MODALITETER)),
                "prosent": a.stillingsprosent,
                "skift": len(skift_liste),
                "timer": total_timer,
                "snitt_uke": round(total_timer / (antall_dager / 7), 1),
                "natt": sum(1 for s in skift_liste if s.type.er_natt),
                "kveld": sum(1 for s in skift_liste if regler.er_kveld(s.type)),
                "helg": sum(1 for s in skift_liste if s.dato.weekday() >= 5),
                "vakter": [
                    {
                        "dato": s.dato.isoformat(),
                        "skift": s.type.navn,
                        "start": s.start.strftime("%H:%M"),
                        "slutt": s.slutt.strftime("%H:%M"),
                        "timer": round(s.varighet.total_seconds() / 3600, 1),
                    }
                    for s in skift_liste
                ],
                "uker": uke_rader,
                **({"rotasjonsgruppe": (idx_a % rotasjon_arg[1]) + 1} if rotasjon_arg else {}),
            }
        )

    pref_innfridd = pref_totalt = 0
    for a in ansatte:
        for s in plan.tildelinger[a.id]:
            if regler.matcher(a.foretrekker, s.type):
                pref_innfridd += 1
                pref_totalt += 1
            elif regler.matcher(a.unnga, s.type):
                pref_totalt += 1

    feil = regler.valider_plan(plan.tildelinger, ansatte, behov, start, antall_dager, defs, True, maks_natter, maks_kvelder, maks_arbeidsdager, fri_etter_helg)
    kriterier = regler.turnus_kriterier(plan.tildelinger, ansatte, start, antall_dager, defs)
    tariff_brudd = regler.tariff_sjekk(plan.tildelinger, ansatte, start, antall_dager, uke_time_norm)

    bevar_blokk = None
    if bevar_par:
        tot = len(bevar_par)
        bevart = sum(1 for a_id, sk in bevar_par if sk in plan.tildelinger.get(a_id, []))
        bevar_blokk = {"aktiv": True, "bevart": bevart, "totalt": tot}

    maks_var = max(d.varighet.total_seconds() / 3600 for d in defs)
    modus = "langvakter 12 t" if maks_var > 10 else "8-timers turnus"
    if rotasjon_arg:
        modus += f" (rotasjonsrullering: {rotasjon_arg[1]} grupper, {rotasjon_arg[0] // 7} ukers syklus)"
    resultat = {
        "modus": modus,
        "bemanning": bemanning_cfg,
        "antall_ansatte": len(ansatte),
        "ansatte_kilde": ansatte_kilde,
        "periode": {
            "start": start.isoformat(),
            "slutt": (start + timedelta(days=antall_dager - 1)).isoformat(),
        },
        "rotasjon": {
            "aktiv": rotasjon_arg is not None,
            "syklus_uker": (rotasjon_arg[0] // 7) if rotasjon_arg else 0,
            "grupper": rotasjon_arg[1] if rotasjon_arg else 0,
        },
        "motor": motor_info,
        "dager": dager,
        "ansatte": ansatt_rader,
        "preferanser": {"innfridd": pref_innfridd, "totalt": pref_totalt},
        "uker": uker,
        "tariff": {
            "norm": uke_time_norm,
            "kriterier": kriterier,
            "brudd": tariff_brudd,
            "grunnlag": [
                "Spekter-overenskomsten del A2 pkt 1.3 (omr\u00e5de 10 \u2013 helseforetak, bl.a. Helse M\u00f8re og Romsdal): "
                "gjennomsnittlig 35,5 t/uke ved arbeid mellom kl. 20.00\u201306.00 og/eller s\u00f8ndagsarbeid minst hver 3. s\u00f8ndag, "
                "og ved d\u00f8gnkontinuerlig skiftarbeid.",
                "33,6 t/uke gjelder helkontinuerlig skiftarbeid og turnus sammenlignbart med dette "
                "(minst 539 t nattarbeid og 231 t s\u00f8ndagsarbeid per \u00e5r, jf. NITO-overenskomsten).",
                "Arbeidsmilj\u00f8loven \u00a7 10-2/10-3 (40 t) er lovfestet tak og gjelder uansett.",
            ],
        },
        "udekket": [
            {
                "skift": s.etikett,
                "dato": s.dato.isoformat(),
                "kompetanse": k.kompetanse,
                "forslag": _dekningsforslag(k.kompetanse, s.etikett),
            }
            for s, k in udekket
        ],
        "skift_koder": koder_defs,
        "skift_klasser": klasse_koder,
        "laaste_feilet": list(getattr(plan, "laaste_feilet", [])) + list(laaste_avvist or []),
        "bevar": bevar_blokk,
        "bevar_merknader": list(bevar_merknader or []),
        "validering": feil,
        "ics": bygg_ics(plan.tildelinger, ansatte, defs, f"Turnusforslag {start.isoformat()}")
    }

    _siste_eksport.clear()
    for a in ansatte:
        if not plan.tildelinger.get(a.id):
            continue
        _siste_eksport[a.navn] = bygg_ics(
            {a.id: plan.tildelinger[a.id]},
            [a],
            defs,
            f"Turnus {a.navn} {start.isoformat()}",
        )
    return resultat


def vaktbytte_json(navn_a: str, navn_b: str, dato_iso: str, skift_navn: str) -> dict:
    if not _siste_plan:
        raise ValueError("Generer en turnus først")
    ctx = _siste_plan
    dato = date.fromisoformat(dato_iso)
    if not ctx["start"] <= dato < ctx["start"] + timedelta(days=ctx["antall_dager"]):
        raise ValueError("Datoen er utenfor den genererte perioden")
    med_navn = {a.navn: a for a in ctx["ansatte"]}
    if navn_a not in med_navn or navn_b not in med_navn:
        raise ValueError("Ukjent ansatt")
    if navn_a == navn_b:
        raise ValueError("Velg to ulike ansatte")
    a, b = med_navn[navn_a], med_navn[navn_b]
    skift_def = next((d for d in ctx["defs"] if d.navn == skift_navn), None)
    if skift_def is None:
        raise ValueError(f"Ukjent skift '{skift_navn}'")
    kategori = "helg" if dato.weekday() >= 5 else "hverdag"
    if kategori not in skift_def.dager:
        raise ValueError(f"{skift_navn} går ikke den dagen")
    skift = Skift(dato, skift_def)

    liste_a = ctx["tildelinger"].get(a.id, [])
    liste_b = ctx["tildelinger"].get(b.id, [])
    if skift not in liste_a:
        raise ValueError(f"{a.navn} har ikke {skift_navn} {dato_iso}")
    skift_b = next((s for s in liste_b if s.dato == dato), None)

    if skift.dato in b.utilgjengelige_dager:
        raise ValueError(f"{b.navn} er utilgjengelig {dato_iso}")
    if skift_b is not None and skift_b.dato in a.utilgjengelige_dager:
        raise ValueError(f"{a.navn} er utilgjengelig {dato_iso}")

    ny_a = [s for s in liste_a if s != skift]
    ny_b = [s for s in liste_b if skift_b is None or s != skift_b]
    if skift_b is not None:
        ny_a.append(skift_b)
    ny_b.append(skift)

    nye_tildelinger = {aid: list(v) for aid, v in ctx["tildelinger"].items()}
    nye_tildelinger[a.id] = sorted(ny_a)
    nye_tildelinger[b.id] = sorted(ny_b)

    feil_for = regler.valider_plan(
        ctx["tildelinger"], ctx["ansatte"], ctx["behov"], ctx["start"],
        ctx["antall_dager"], ctx["defs"], True, ctx.get("maks_natter", 2), ctx.get("maks_kvelder", 2),
        ctx.get("maks_arbeidsdager", 4), ctx.get("fri_etter_helg", True),
    )
    feil_etter = regler.valider_plan(
        nye_tildelinger, ctx["ansatte"], ctx["behov"], ctx["start"],
        ctx["antall_dager"], ctx["defs"], True, ctx.get("maks_natter", 2), ctx.get("maks_kvelder", 2),
        ctx.get("maks_arbeidsdager", 4), ctx.get("fri_etter_helg", True),
    )
    nye_brudd = [f for f in feil_etter if f not in feil_for]
    if nye_brudd:
        return {"ok": False, "brudd": nye_brudd}

    ctx["tildelinger"] = nye_tildelinger
    plan = Plan(dict(nye_tildelinger), list(ctx["udekket"]))
    resultat = _resultat_fra_plan(
        plan, ctx["ansatte"], ctx["behov"], ctx["bemanning"], ctx["start"],
        ctx["antall_dager"], ctx["defs"], ctx["uke_time_norm"],
        ctx["rotasjon_arg"], ctx["ansatte_kilde"], ctx["udekket"],
        maks_natter=ctx.get("maks_natter", 2), maks_kvelder=ctx.get("maks_kvelder", 2),
        maks_arbeidsdager=ctx.get("maks_arbeidsdager", 4), fri_etter_helg=ctx.get("fri_etter_helg", True),
        bevar_par=ctx.get("bevar_par"),
    )
    if skift_b is not None:
        melding = f"{navn_a} og {navn_b} byttet vakter {dato_iso}: {skift_navn} mot {skift_b.type.navn}"
    else:
        melding = f"{navn_b} overtok {skift_navn} {dato_iso} fra {navn_a}"
    return {"ok": True, "melding": melding, "resultat": resultat}


def valider_json(tekst: str, filnavn: str, stillingsprosent: float) -> dict:
    vakter, merknader = les_ics_tekst(tekst)
    if not vakter:
        return {"fil": filnavn, "vakter": 0, "merknader": merknader, "feil": [], "typer": {}}
    typer: dict[str, dict] = {}
    for v in vakter:
        rad = typer.setdefault(v.etikett, {"antall": 0, "timer": 0.0, "kategori": v.kategori})
        rad["antall"] += 1
        rad["timer"] += v.varighet.total_seconds() / 3600
    return {
        "fil": filnavn,
        "vakter": len(vakter),
        "timer": sum(v.varighet.total_seconds() / 3600 for v in vakter),
        "periode": {"start": vakter[0].start.isoformat(), "slutt": vakter[-1].slutt.isoformat()},
        "typer": typer,
        "merknader": merknader,
        "feil": regler.valider_vakter(vakter, stillingsprosent, "Deg"),
    }


def _generer_arg(data: dict) -> dict:
    start = date.fromisoformat(data["start"])
    dager = max(1, min(int(data.get("dager", 14)), 84))
    norm = float(data.get("uke_time_norm", 40) or 40)
    norm = max(20.0, min(40.0, norm))
    skift_defs = skift_lager.parse_liste(data["skift"]) if data.get("skift") else None
    return {
        "start": start,
        "antall_dager": dager,
        "langvakter": bool(data.get("langvakter")),
        "bemanning": data.get("bemanning"),
        "uke_time_norm": norm,
        "skift_defs": skift_defs,
        "rotasjon": bool(data.get("rotasjon")),
        "syklus_uker": int(data.get("syklus_uker", 4) or 4),
        "motor": str(data.get("motor", "greedy")),
        "laaste": data.get("laaste"),
        "helg_hver_n": _helg_arg(data.get("helg_hver_n")),
        "maks_natter": _maks_natter_arg(data.get("maks_natter")),
        "maks_kvelder": _maks_kvelder_arg(data.get("maks_kvelder")),
        "maks_arbeidsdager": _maks_arbeidsdager_arg(data.get("maks_arbeidsdager")),
        "fri_etter_helg": bool(data.get("fri_etter_helg", True)),
        "bevar_ics": data.get("bevar_ics") or None,
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, kode: int, innhold: bytes, type_: str) -> None:
        self.send_response(kode)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(innhold)))
        self.end_headers()
        self.wfile.write(innhold)

    def _avvis(self, melding: str, kode: int = 403) -> None:
        self._send(kode, json.dumps({"feil": melding}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _sjekk_lokal_tilgang(self) -> str | None:
        if _host_navn(self.headers.get("Host")) not in _LOKALE_HOSTER:
            return "Ugyldig Host-header \u2013 serveren er kun tilgjengelig fra localhost"
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            vert = urllib.parse.urlsplit(origin).hostname or ""
            if _host_navn(vert) not in {"localhost", "127.0.0.1", "::1"}:
                return "Ugyldig Origin \u2013 serveren er kun tilgjengelig fra localhost"
        return None

    def do_GET(self) -> None:
        feil = self._sjekk_lokal_tilgang()
        if feil:
            self._avvis(feil)
            return
        sti = urllib.parse.urlsplit(self.path).path
        if sti == "/api/eksport":
            spørring = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            navn = spørring.get("navn", [""])[0]
            ics = _siste_eksport.get(navn)
            if not ics:
                self._send(404, b'{"feil": "Ingen generert turnus funnet for denne personen"}', "application/json; charset=utf-8")
                return
            filnavn = "".join(c if c.isalnum() else "_" for c in navn) or "ansatt"
            self.send_response(200)
            self.send_header("Content-Type", "text/calendar; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="turnus_{filnavn}.ics"')
            self.send_header("Content-Length", str(len(ics.encode("utf-8"))))
            self.end_headers()
            self.wfile.write(ics.encode("utf-8"))
        elif sti in ("/", "/index.html"):
            self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif sti == "/api/ansatte":
            lagrede = ansatte_lager.les_lagrede()
            if lagrede:
                kilde = "lagret"
                rader = [ansatte_lager.til_rad(a) for a in lagrede]
            else:
                kilde = "demo"
                defs = skift_lager.skift_defs_for(False)
                pool = bygg_ansatte(bygg_behov(standard_bemanning(defs), defs), defs)
                rader = [ansatte_lager.til_rad(a) for a in pool]
            resultat = {"kilde": kilde, "modaliteter": MODALITETER, "ansatte": rader}
            self._send(200, json.dumps(resultat, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif sti == "/api/forvalg":
            resultat = {"forvalg": forvalg_lager.les_alle()}
            self._send(200, json.dumps(resultat, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif sti == "/api/planer":
            spørring = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            navn = spørring.get("navn", [""])[0].strip()
            if navn:
                post = plan_lager.les(navn)
                if not post:
                    self._send(404, json.dumps({"feil": f"Fant ikke planen '{navn}'"}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                    return
                self._send(200, json.dumps(post, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            else:
                resultat = {"planer": plan_lager.les_alle()}
                self._send(200, json.dumps(resultat, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif sti == "/api/skift":
            lagrede = skift_lager.les_lagrede()
            defs = lagrede or skift_lager.standard()
            resultat = {
                "kilde": "lagret" if lagrede else "standard",
                "versjon": VERSJON,
                "skift": [skift_lager.til_rad(d) for d in defs],
            }
            self._send(200, json.dumps(resultat, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif sti == "/api/llm/status":
            self._send(200, json.dumps(llm_tolk.ollama_status(), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        else:
            self._send(404, b"ikke funnet", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        sti = urllib.parse.urlsplit(self.path).path
        feil = self._sjekk_lokal_tilgang()
        if not feil and sti != "/api/valider":
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                feil = "Content-Type må være application/json"
        if feil:
            self._avvis(feil)
            return
        lengde = int(self.headers.get("Content-Length", 0))
        if lengde > MAKS_KROPP:
            self._avvis("Forespørselen er for stor (maks 5 MB)", 413)
            return
        kropp = self.rfile.read(lengde)
        try:
            if sti == "/api/generer":
                data = json.loads(kropp)
                resultat = generer_json(**_generer_arg(data))
            elif sti == "/api/hva-om":
                data = json.loads(kropp)
                args = _generer_arg(data)
                ansatte_sim, advarsler = _ansatte_fra_rader(data.get("ansatte") or [])
                args["ansatte_overstyr"] = ansatte_sim
                resultat = generer_json(**args)
                resultat["sim_advarsler"] = advarsler
            elif sti == "/api/planer":
                data = json.loads(kropp)
                post = plan_lager.lagre(data.get("navn"), data.get("resultat"), data.get("parametre"))
                resultat = {"ok": True, "navn": post["navn"], "antall": len(plan_lager.les_alle())}
            elif sti == "/api/skift":
                data = json.loads(kropp)
                antall, defs = skift_lager.lagre(data)
                resultat = {"ok": True, "antall": antall, "skift": [skift_lager.til_rad(d) for d in defs]}
            elif sti == "/api/forvalg":
                data = json.loads(kropp)
                profil = forvalg_lager.lagre(data)
                resultat = {"ok": True, "navn": profil["navn"], "antall": len(forvalg_lager.les_alle())}
            elif sti == "/api/forvalg/last":
                data = json.loads(kropp)
                navn = str(data.get("navn", "")).strip()
                profil = forvalg_lager.les(navn)
                if not profil:
                    self._send(404, json.dumps({"feil": f"Fant ikke forvalg '{navn}'"}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                    return
                skift = profil.get("skift")
                if isinstance(skift, list) and skift:
                    skift_lager.lagre(skift)
                ansatte = profil.get("ansatte")
                if isinstance(ansatte, list) and ansatte:
                    ansatte_lager.lagre(ansatte)
                resultat = {"ok": True, "profil": profil}
            elif sti == "/api/vaktbytte":
                data = json.loads(kropp)
                resultat = vaktbytte_json(
                    str(data.get("navn_a", "")).strip(),
                    str(data.get("navn_b", "")).strip(),
                    str(data.get("dato", "")).strip(),
                    str(data.get("skift", "")).strip(),
                )
            elif sti == "/api/tolk-onsker":
                data = json.loads(kropp)
                resultat = llm_tolk.tolk(
                    str(data.get("fritekst", "")),
                    data.get("ansatt") or {},
                    [str(s) for s in (data.get("skift") or [])],
                    [str(m) for m in (data.get("modaliteter") or [])],
                    str(data.get("modell") or "") or None,
                )
            elif sti == "/api/ansatte":
                data = json.loads(kropp)
                antall, advarsler = ansatte_lager.lagre(data)
                resultat = {"ok": True, "antall": antall, "advarsler": advarsler}
            elif sti.startswith("/api/valider"):
                spørring = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                filnavn = spørring.get("filnavn", ["turnus.ics"])[0]
                prosent = float(spørring.get("prosent", ["100"])[0])
                resultat = valider_json(kropp.decode("utf-8-sig", errors="replace"), filnavn, prosent)
            else:
                self._send(404, b'{"feil": "ukjent endepunkt"}', "application/json; charset=utf-8")
                return
            self._send(200, json.dumps(resultat, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        except Exception as e:
            melding = json.dumps({"feil": str(e)}, ensure_ascii=False).encode("utf-8")
            self._send(400, melding, "application/json; charset=utf-8")

    def do_DELETE(self) -> None:
        feil = self._sjekk_lokal_tilgang()
        if feil:
            self._avvis(feil)
            return
        sti = urllib.parse.urlsplit(self.path).path
        if sti == "/api/forvalg":
            spørring = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            navn = spørring.get("navn", [""])[0].strip()
            if not navn:
                self._send(400, json.dumps({"feil": "navn må oppgis"}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                return
            slettet = forvalg_lager.slett(navn)
            self._send(200, json.dumps({"ok": slettet}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif sti == "/api/planer":
            spørring = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            navn = spørring.get("navn", [""])[0].strip()
            if not navn:
                self._send(400, json.dumps({"feil": "navn må oppgis"}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                return
            slettet = plan_lager.slett(navn)
            self._send(200, json.dumps({"ok": slettet}, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        else:
            self._send(404, b"ikke funnet", "text/plain; charset=utf-8")

    def log_message(self, *args) -> None:
        pass


ADRESSE_KANDIDATER = (
    ("127.0.0.1", socket.AF_INET),
    ("::1", socket.AF_INET6),
    ("", socket.AF_INET),
)


def start(port: int = 8765) -> None:
    server = None
    url = None
    sistefeil: Exception | None = None
    for adresse, familie in ADRESSE_KANDIDATER:
        for p in range(port, port + 20):
            try:
                ThreadingHTTPServer.address_family = familie
                server = ThreadingHTTPServer((adresse, p), Handler)
                url = f"http://[{adresse}]:{p}" if familie == socket.AF_INET6 else f"http://{adresse or 'localhost'}:{p}"
                break
            except OSError as e:
                sistefeil = e
                if p == port:
                    print(f"Port {p} på '{adresse or 'alle grensesnitt'}' utilgjengelig: {e}")
        if server is not None:
            break
    if server is None:
        raise SystemExit(
            f"Fant ingen ledig adresse/port fra {port}. Siste feil: {sistefeil}\n"
            f"Sjekk om gamle instanser kjører: lsof -nP -iTCP:{port}-{port + 19} -sTCP:LISTEN\n"
            f"Eller start på en annen port: ./run.sh --gui --port 9000"
        )
    if server.server_address[0] not in ("127.0.0.1", "::1"):
        print("MERK: Serveren lytter på alle lokale grensesnitt (kunne ikke binde loopback).")
    print(f"Turnusplan kjører på {url}  (Ctrl+C for å avslutte)")
    threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
