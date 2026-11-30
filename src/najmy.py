# Pronájmy — denní snímek nabídek k pronájmu (byty, domy) ze Sreality v celé
# ČR, s historií změn nájmu a zmizení (2026-11-30, na žádost uživatele).
# Podklad pro odhad nájmu v Ocenito (nájmy v nabídkách v okolí vedle úřední
# cenové mapy nájemného MF).
#
# Spouštět z kořene projektu:
#   python -m src.najmy stahnout                    # byty + domy × 14 krajů
#   python -m src.najmy stahnout --kategorie byt --kraje 10 --max-stranek 2
#   python -m src.najmy prehled                     # stav tabulky najmy
#   python -m src.najmy sync                        # pošle změny do Ocenito (/api/sync {najmy})
#   python -m src.najmy presnost                    # jak přesně medián okolí odhadne nájem
#
# Ukládá do STEJNÉ databáze data/trh.db jako src/trh.py (zálohuje ji release
# „trh-db"), ale do vlastních tabulek najmy / najmy_udalosti — tabulky nabidky
# (prodeje) se nedotýká, takže statistiky, model ani příležitosti z trh.py se
# nemění. Stejná pravidla: nic se nemaže, zmizelé se deaktivují jen po
# kompletním průchodu segmentu (≥ 90 % z počtu hlášeného API). Fotky ani
# texty inzerátů se neukládají.
#
# Pozor: jde o NABÍDKOVÉ nájmy (kolik pronajímatel chce), ne sjednané.
# Sreality navíc nemá všechny pronájmy na trhu.
import argparse
import hashlib
import json
import math
import os
import statistics
import sys
import time
from datetime import date, datetime

import requests

from .trh import KRAJE, LIMIT, MAX_OFFSET, PAUZA_S, POI, SUB_SLUG, _m2, _slug, _stranka, connect

KATEGORIE = {"byt": 1, "dum": 2}
KATEGORIE_URL = {"byt": "byt", "dum": "dum"}
# Měsíční nájem v tomto rozpětí, jinak „na vyžádání“ nebo překlep (Sreality
# posílá 0 nebo 1 Kč u ceny na vyžádání).
MIN_NAJEM = 1_000
MAX_NAJEM = 1_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS najmy (
    hash_id TEXT PRIMARY KEY,
    kategorie TEXT NOT NULL, podtyp TEXT, nazev TEXT, url TEXT,
    kraj TEXT, okres TEXT, obec TEXT, cast_obce TEXT, ulice TEXT,
    lat REAL, lon REAL, presnost_polohy TEXT,
    plocha_m2 REAL, pozemek_m2 REAL,
    najem_czk REAL, najem_m2 REAL, jednotka_ceny TEXT,
    najem_prvni REAL, pocet_zmen INTEGER DEFAULT 0,
    poi TEXT,
    datum_prvni TEXT NOT NULL, datum_posledni TEXT NOT NULL,
    aktivni INTEGER DEFAULT 1, datum_zmizeni TEXT
);
CREATE INDEX IF NOT EXISTS ix_najmy_kat_kraj ON najmy (kategorie, kraj, aktivni);
CREATE INDEX IF NOT EXISTS ix_najmy_poloha ON najmy (lat, lon);

-- typ: nova | zmena_najmu | zmizela | znovu
CREATE TABLE IF NOT EXISTS najmy_udalosti (
    id INTEGER PRIMARY KEY, hash_id TEXT NOT NULL, datum TEXT NOT NULL,
    typ TEXT NOT NULL, najem_pred REAL, najem_po REAL
);
CREATE INDEX IF NOT EXISTS ix_najmy_udal_hash ON najmy_udalosti (hash_id);

CREATE TABLE IF NOT EXISTS najmy_behy (
    id INTEGER PRIMARY KEY, datum TEXT, cas_start TEXT, cas_konec TEXT,
    kategorie TEXT, kraj TEXT, celkem_api INTEGER, videno INTEGER,
    kompletni INTEGER, zmizelo INTEGER, poznamka TEXT
);
CREATE TABLE IF NOT EXISTS najmy_d1_stav (hash_id TEXT PRIMARY KEY, otisk TEXT);
"""


def pripoj():
    con = connect()
    con.executescript(SCHEMA)
    return con


# ---------------------------------------------------------------- parsování


def _najem(e: dict):
    """Měsíční nájem. Sreality ho u pronájmu uvádí „za měsíc“ (výjimečně
    „za nemovitost“ — i tehdy je to měsíční částka); u ceny „za m²“ je celková
    částka v price_summary_czk."""
    jednotka = (e.get("price_unit_cb") or {}).get("name") or ""
    v = e.get("price_summary_czk") if "m²" in jednotka else e.get("price_czk")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if MIN_NAJEM <= v <= MAX_NAJEM else None


def _url(e: dict, kategorie: str, podtyp: str | None, sub_id, hash_id: str) -> str:
    loc = e.get("locality") or {}
    casti = [loc.get("city_seo_name"), loc.get("citypart_seo_name"), loc.get("street_seo_name")]
    slug = "-".join(c for c in casti if c) or "x"
    sub = SUB_SLUG.get(sub_id) or _slug(podtyp or "x")
    return f"https://www.sreality.cz/detail/pronajem/{KATEGORIE_URL[kategorie]}/{sub}/{slug}/{hash_id}"


def zaznam(e: dict, kategorie: str, kraj: str) -> dict:
    hash_id = str(e.get("hash_id"))
    nazev = e.get("advert_name") or ""
    podtyp = (e.get("category_sub_cb") or {}).get("name")
    loc = e.get("locality") or {}
    plocha = _m2(nazev)
    najem = _najem(e)
    poi = {p: e.get(f"poi_{p}_distance") for p in POI if e.get(f"poi_{p}_distance") is not None}
    return {
        "hash_id": hash_id, "kategorie": kategorie, "podtyp": podtyp, "nazev": nazev,
        "url": _url(e, kategorie, podtyp, (e.get("category_sub_cb") or {}).get("value"), hash_id),
        "kraj": kraj, "okres": loc.get("district"), "obec": loc.get("city"),
        "cast_obce": loc.get("citypart"), "ulice": loc.get("street") or None,
        "lat": loc.get("gps_lat"), "lon": loc.get("gps_lon"),
        "presnost_polohy": loc.get("inaccuracy_type"),
        "plocha_m2": plocha, "pozemek_m2": _m2(nazev, za="pozemek"),
        "najem_czk": najem,
        "najem_m2": round(najem / plocha, 1) if najem and plocha else None,
        "jednotka_ceny": (e.get("price_unit_cb") or {}).get("name"),
        "poi": ",".join(f"{k}:{v}" for k, v in poi.items()) or None,
    }


# ---------------------------------------------------------------- zápis


SLOUPCE = ["kategorie", "podtyp", "nazev", "url", "kraj", "okres", "obec", "cast_obce",
           "ulice", "lat", "lon", "presnost_polohy", "plocha_m2", "pozemek_m2",
           "najem_czk", "najem_m2", "jednotka_ceny", "poi"]


def uloz(con, z: dict, dnes: str) -> str:
    """Stejná logika jako trh.uloz, jen nad tabulkou najmy."""
    stara = con.execute("SELECT najem_czk, aktivni FROM najmy WHERE hash_id=?", (z["hash_id"],)).fetchone()
    if stara is None:
        con.execute(
            f"INSERT INTO najmy (hash_id, {', '.join(SLOUPCE)}, najem_prvni, datum_prvni, datum_posledni, aktivni) "
            f"VALUES (:hash_id, {', '.join(':' + c for c in SLOUPCE)}, :najem_czk, :dnes, :dnes, 1)",
            {**z, "dnes": dnes})
        con.execute("INSERT INTO najmy_udalosti (hash_id, datum, typ, najem_po) VALUES (?, ?, 'nova', ?)",
                    (z["hash_id"], dnes, z["najem_czk"]))
        return "nova"
    typ = ""
    if not stara["aktivni"]:
        typ = "znovu"
        con.execute("INSERT INTO najmy_udalosti (hash_id, datum, typ, najem_pred, najem_po) VALUES (?, ?, 'znovu', ?, ?)",
                    (z["hash_id"], dnes, stara["najem_czk"], z["najem_czk"]))
    zmena = (z["najem_czk"] is not None and stara["najem_czk"] is not None
             and abs(z["najem_czk"] - stara["najem_czk"]) >= 1)
    if zmena:
        typ = typ or "zmena_najmu"
        con.execute("INSERT INTO najmy_udalosti (hash_id, datum, typ, najem_pred, najem_po) VALUES (?, ?, 'zmena_najmu', ?, ?)",
                    (z["hash_id"], dnes, stara["najem_czk"], z["najem_czk"]))
    # nájem „na vyžádání“ (None) nepřepíše poslední známý
    upd = ", ".join(f"{c}=COALESCE(:{c}, {c})" if c in ("najem_czk", "najem_m2") else f"{c}=:{c}" for c in SLOUPCE)
    con.execute(f"UPDATE najmy SET {upd}, datum_posledni=:dnes, aktivni=1, datum_zmizeni=NULL, "
                f"pocet_zmen=pocet_zmen+:zmena WHERE hash_id=:hash_id", {**z, "dnes": dnes, "zmena": int(zmena)})
    return typ


# ---------------------------------------------------------------- stahování


def stahni_segment(con, kategorie: str, kraj_id: int, dnes: str, max_stranek: int | None = None) -> dict:
    params = {"category_main_cb": KATEGORIE[kategorie], "category_type_cb": 2, "locality_region_id": kraj_id}
    kraj = KRAJE[kraj_id]
    start = datetime.now().isoformat(timespec="seconds")
    videne, stat = set(), {"nova": 0, "zmena_najmu": 0, "znovu": 0}
    celkem, offset, poznamka, kompletni = None, 0, "", False
    try:
        while True:
            data = _stranka(params, offset)
            if celkem is None:
                celkem = (data.get("pagination") or {}).get("total") or 0
            vysledky = data.get("results") or []
            for e in vysledky:
                z = zaznam(e, kategorie, kraj)
                videne.add(z["hash_id"])
                t = uloz(con, z, dnes)
                if t:
                    stat[t] += 1
            offset += LIMIT
            if not vysledky or offset >= celkem:
                kompletni = True
                break
            if offset > MAX_OFFSET:
                poznamka = f"nad limit API ({celkem} nabídek, staženo {len(videne)})"
                break
            if max_stranek and offset >= max_stranek * LIMIT:
                poznamka = f"omezeno na {max_stranek} stránek"
                break
            time.sleep(PAUZA_S)
    except RuntimeError as ex:
        poznamka = str(ex)

    zmizelo = 0
    if kompletni and celkem and len(videne) >= 0.9 * celkem:
        con.execute("CREATE TEMP TABLE IF NOT EXISTS _videne_najmy (h TEXT PRIMARY KEY)")
        con.execute("DELETE FROM _videne_najmy")
        con.executemany("INSERT OR IGNORE INTO _videne_najmy VALUES (?)", ((h,) for h in videne))
        mizi = con.execute("SELECT hash_id, najem_czk FROM najmy WHERE aktivni=1 AND kategorie=? AND kraj=? "
                           "AND hash_id NOT IN (SELECT h FROM _videne_najmy)", (kategorie, kraj)).fetchall()
        for h, najem in mizi:
            con.execute("UPDATE najmy SET aktivni=0, datum_zmizeni=? WHERE hash_id=?", (dnes, h))
            con.execute("INSERT INTO najmy_udalosti (hash_id, datum, typ, najem_pred) VALUES (?, ?, 'zmizela', ?)",
                        (h, dnes, najem))
        zmizelo = len(mizi)
    elif kompletni:
        poznamka = poznamka or f"viděno jen {len(videne)} z {celkem}, deaktivace přeskočena"
        kompletni = False

    con.execute("INSERT INTO najmy_behy (datum, cas_start, cas_konec, kategorie, kraj, celkem_api, videno, "
                "kompletni, zmizelo, poznamka) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (dnes, start, datetime.now().isoformat(timespec="seconds"), kategorie, kraj,
                 celkem, len(videne), int(kompletni), zmizelo, poznamka or None))
    con.commit()
    print(f"nájem {kategorie:4} {kraj:16} API {celkem or 0:5}  staženo {len(videne):5}  nové {stat['nova']:4}  "
          f"změna {stat['zmena_najmu']:4}  znovu {stat['znovu']:3}  zmizelo {zmizelo:4}  "
          f"{'OK' if kompletni else 'NEÚPLNÉ: ' + poznamka}")
    return {"kompletni": kompletni, "videno": len(videne)}


def stahnout(kategorie=None, kraje=None, max_stranek=None) -> int:
    con = pripoj()
    dnes = date.today().isoformat()
    vysledky = [stahni_segment(con, kat, k, dnes, max_stranek)
                for kat in (kategorie or KATEGORIE) for k in (kraje or KRAJE)]
    con.close()
    print(f"Pronájmy hotovo: {len(vysledky)} segmentů, neúplných {sum(not v['kompletni'] for v in vysledky)}.")
    return 1 if sum(v["videno"] for v in vysledky) == 0 else 0


def prehled():
    con = pripoj()
    for r in con.execute("SELECT kategorie, SUM(aktivni) a, COUNT(*) c, "
                         "SUM(aktivni AND najem_czk IS NOT NULL AND lat IS NOT NULL AND plocha_m2 > 0) s "
                         "FROM najmy GROUP BY kategorie"):
        print(f"  pronájem {r['kategorie']:4} aktivních {r['a']:6}  s nájmem, plochou a polohou {r['s']:6}  "
              f"celkem v historii {r['c']:6}")
    r = con.execute("SELECT datum, SUM(kompletni) k, COUNT(*) c FROM najmy_behy GROUP BY datum "
                    "ORDER BY datum DESC LIMIT 1").fetchone()
    if r:
        print(f"  poslední běh {r['datum']}: kompletních segmentů {r['k']} z {r['c']}")
    con.close()


# ---------------------------------------------------------------- Ocenito (D1)


# Stejný vzorec mřížky jako lib/mrizka.js v Ocenito (buňka ~5,5 km); buňku
# do D1 počítá až Ocenito při příjmu, tady slouží jen měření přesnosti.
def bunka(lat, lon):
    return math.floor(lat / 0.05) * 1000 + math.floor(lon / 0.08)


SYNC_POLE = ["hash_id", "kategorie", "podtyp", "nazev", "url", "obec", "cast_obce", "lat", "lon",
             "plocha_m2", "najem_czk", "najem_prvni", "pocet_zmen", "datum_prvni", "datum_zmizeni", "aktivni"]
SYNC_DAVKA = 500


def sync(max_radku: int = 20_000) -> int:
    """Pošle do Ocenito jen změněné pronájmy (otisk v najmy_d1_stav, stejně
    jako trh.sync). Posílají se jen řádky použitelné pro srovnání (nájem,
    plocha, poloha) a zmizelé, aby se v D1 deaktivovaly."""
    url = os.environ.get("OCENITO_SYNC_URL", "https://ocenito.cz/api/sync")
    klic = os.environ.get("OCENITO_SYNC_KLIC")
    if not klic:
        print("Chybí OCENITO_SYNC_KLIC — synchronizaci pronájmů přeskakuji.")
        return 1
    con = pripoj()
    odeslano = dict(con.execute("SELECT hash_id, otisk FROM najmy_d1_stav"))
    zmeny = []
    for r in con.execute(f"SELECT {', '.join(SYNC_POLE)} FROM najmy WHERE najem_czk IS NOT NULL "
                         "AND lat IS NOT NULL AND plocha_m2 > 0"):
        d = dict(r)
        otisk = hashlib.sha1(json.dumps(d, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        if odeslano.get(d["hash_id"]) != otisk:
            zmeny.append((d, otisk))
    celkem = len(zmeny)
    zmeny = zmeny[:max_radku]
    print(f"Změněných pronájmů {celkem}, posílám {len(zmeny)}.")
    poslano = 0
    for i in range(0, len(zmeny), SYNC_DAVKA):
        davka = zmeny[i:i + SYNC_DAVKA]
        for pokus in range(3):
            try:
                r = requests.post(url, json={"najmy": [d for d, _ in davka]},
                                  headers={"Authorization": f"Bearer {klic}"}, timeout=60)
                if r.status_code == 200:
                    break
                print(f"  dávka {i}: HTTP {r.status_code} {r.text[:150]}")
            except requests.RequestException as ex:
                print(f"  dávka {i}: {ex}")
            time.sleep(5 * (pokus + 1))
        else:
            print("Synchronizace pronájmů přerušena, zbytek se pošle příště.")
            break
        con.executemany("INSERT OR REPLACE INTO najmy_d1_stav VALUES (?, ?)", [(d["hash_id"], o) for d, o in davka])
        con.commit()
        poslano += len(davka)
    con.close()
    print(f"Odesláno {poslano} pronájmů, zbývá {celkem - poslano}.")
    return 0 if poslano == len(zmeny) else 1


# ---------------------------------------------------------------- přesnost


def _km(a_lat, a_lon, b_lat, b_lon):
    dlat, dlon = math.radians(b_lat - a_lat), math.radians(b_lon - a_lon)
    h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a_lat)) * math.cos(math.radians(b_lat)) * math.sin(dlon / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


# Stejné parametry jako najmyVOkoli v Ocenito (lib/najem.js) — při změně upravit obojí.
OKRUHY_KM = (1.5, 3.0, 6.0)
MIN_SROVNANI = 6
POMER_PLOCHY = (0.6, 1.6)
# Do srovnání nepatří pronájem jednoho pokoje a nesmyslný nájem za m² (prodejní
# cena zadaná jako nájem, překlep v ploše) — ověřeno na listopadových datech.
NAJEM_M2_ROZPETI = (60, 1500)
BEZ_PODTYPU = ("Pokoj",)


def odhad_z_okoli(cil: dict, ostatni: list[dict]):
    """Medián Kč/m² nájmů podobně velkých bytů v nejmenším okruhu, kde jich je
    aspoň MIN_SROVNANI, × plocha. None, když jich je málo i v největším okruhu."""
    p = cil["plocha_m2"]
    podobne = [o for o in ostatni if POMER_PLOCHY[0] * p <= o["plocha_m2"] <= POMER_PLOCHY[1] * p]
    for r in OKRUHY_KM:
        v = [o["najem_czk"] / o["plocha_m2"] for o in podobne
             if _km(cil["lat"], cil["lon"], o["lat"], o["lon"]) <= r]
        if len(v) >= MIN_SROVNANI:
            return statistics.median(v) * p, len(v), r
    return None


def presnost(vzorku: int = 1500) -> None:
    """Změří, jak přesně medián nájmů v okolí odhadne nájem bytu, který mezi
    srovnáními není (leave-one-out nad aktivními byty). Odchylka je vůči
    NABÍDKOVÉMU nájmu jiného inzerátu, ne vůči sjednanému."""
    import random
    con = pripoj()
    byty = [dict(r) for r in con.execute(
        "SELECT hash_id, kraj, lat, lon, plocha_m2, najem_czk FROM najmy WHERE aktivni=1 AND kategorie='byt' "
        "AND najem_czk IS NOT NULL AND lat IS NOT NULL AND plocha_m2 BETWEEN 15 AND 300 "
        f"AND najem_czk / plocha_m2 BETWEEN {NAJEM_M2_ROZPETI[0]} AND {NAJEM_M2_ROZPETI[1]} "
        f"AND COALESCE(podtyp, '') NOT IN ({', '.join(repr(x) for x in BEZ_PODTYPU)})")]
    con.close()
    # hrubá mřížka, ať se okolí nehledá přes celou ČR
    mriz = {}
    for b in byty:
        mriz.setdefault(bunka(b["lat"], b["lon"]), []).append(b)
    random.seed(1)
    vzorek = random.sample(byty, min(vzorku, len(byty)))
    chyby, bez = {}, 0
    for c in vzorek:
        y, x = math.floor(c["lat"] / 0.05), math.floor(c["lon"] / 0.08)
        okoli = [o for dy in (-1, 0, 1) for dx in (-1, 0, 1) for o in mriz.get((y + dy) * 1000 + x + dx, [])
                 if o["hash_id"] != c["hash_id"]]
        o = odhad_z_okoli(c, okoli)
        if not o:
            bez += 1
            continue
        chyby.setdefault(c["kraj"] == "Praha" and "Praha" or "mimo Prahu", []).append(abs(o[0] / c["najem_czk"] - 1))
    print(f"Vzorek {len(vzorek)} bytů, bez dost srovnání v okolí {bez}.")
    for k, v in sorted(chyby.items()):
        v.sort()
        q = lambda p: v[min(len(v) - 1, int(p * len(v)))] * 100
        print(f"  {k:11} n={len(v):5}  medián odchylky {q(0.5):4.1f} %  2/3 do {q(0.67):4.1f} %  "
              f"80 % do {q(0.8):4.1f} %")


def main():
    ap = argparse.ArgumentParser(prog="najmy", description="Pronájmy (Sreality, celá ČR)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("stahnout", help="stáhne aktuální nabídky k pronájmu a zapíše změny")
    p.add_argument("--kategorie", nargs="+", choices=list(KATEGORIE))
    p.add_argument("--kraje", nargs="+", type=int, choices=list(KRAJE))
    p.add_argument("--max-stranek", type=int, help="jen pro test: max. stránek na segment")
    sub.add_parser("prehled", help="vypíše stav tabulky najmy")
    p = sub.add_parser("sync", help="pošle změněné pronájmy do Ocenito")
    p.add_argument("--max", type=int, default=20_000)
    p = sub.add_parser("presnost", help="změří přesnost mediánu nájmů v okolí")
    p.add_argument("--vzorku", type=int, default=1500)
    a = ap.parse_args()
    if a.cmd == "stahnout":
        sys.exit(stahnout(a.kategorie, a.kraje, a.max_stranek))
    elif a.cmd == "prehled":
        prehled()
    elif a.cmd == "sync":
        sys.exit(sync(a.max))
    elif a.cmd == "presnost":
        presnost(a.vzorku)


if __name__ == "__main__":
    main()
