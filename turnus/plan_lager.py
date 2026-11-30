from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

from .lager import skriv_atomisk

MAPPE = Path(__file__).resolve().parent.parent / "planer"


class PlanFeil(ValueError):
    pass


def _filnavn(navn: str) -> str:
    s = re.sub(r"[^A-Za-z0-9\u00e6\u00f8\u00e5\u00c6\u00d8\u00c5_-]+", "_", navn.strip())
    return s or "plan"


def lagre(navn, resultat, parametre=None) -> dict:
    navn = str(navn or "").strip()
    if not navn:
        raise PlanFeil("Forslaget m\u00e5 ha et navn")
    if not isinstance(resultat, dict) or not isinstance(resultat.get("periode"), dict):
        raise PlanFeil("Ugyldig resultat \u2013 generer et forslag f\u00f8rst")
    MAPPE.mkdir(exist_ok=True)
    post = {
        "navn": navn,
        "lagret": datetime.now().isoformat(timespec="seconds"),
        "parametre": parametre or {},
        "resultat": resultat,
    }
    skriv_atomisk(MAPPE / (_filnavn(navn) + ".json"), json.dumps(post, ensure_ascii=False))
    return post


def les_alle() -> list[dict]:
    if not MAPPE.exists():
        return []
    summer = []
    for fil in sorted(MAPPE.glob("*.json")):
        try:
            post = json.loads(fil.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"ADVARSEL: {fil.name} kunne ikke leses ({e}) \u2013 hopper over.", file=sys.stderr)
            continue
        res = post.get("resultat") or {}
        summer.append(
            {
                "navn": str(post.get("navn") or fil.stem),
                "lagret": str(post.get("lagret") or ""),
                "periode": res.get("periode", {}),
                "antall_ansatte": res.get("antall_ansatte", 0),
                "udekket": len(res.get("udekket") or []),
                "brudd": len(res.get("validering") or []),
                "motor": (res.get("motor") or {}).get("navn", ""),
            }
        )
    return sorted(summer, key=lambda s: s["lagret"], reverse=True)


def les(navn: str) -> dict | None:
    navn = str(navn or "").strip()
    if not navn:
        return None
    fil = MAPPE / (_filnavn(navn) + ".json")
    if not fil.exists():
        return None
    try:
        return json.loads(fil.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"ADVARSEL: {fil.name} kunne ikke leses ({e}).", file=sys.stderr)
        return None


def slett(navn: str) -> bool:
    navn = str(navn or "").strip()
    fil = MAPPE / (_filnavn(navn) + ".json") if navn else None
    if not fil or not fil.exists():
        return False
    fil.unlink()
    return True
