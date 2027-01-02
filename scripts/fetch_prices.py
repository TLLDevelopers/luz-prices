#!/usr/bin/env python3
"""Descarga los precios day-ahead (DE-LU, AT, NL, PL) de Energy-Charts, con SMARD
de respaldo, y los guarda como JSON estatico versionado en site/v1/.

Pide un dia por peticion, para que un fallo no arrastre a los demas, y
solo los dias locales que faltan o estan incompletos: primero hoy, despues
manana (desde las 12:45 locales) y por ultimo los huecos, del mas reciente al
mas antiguo. Respeta el limite de 2 peticiones por minuto de la API (35 s entre
una y la siguiente) y repesca lo fallido hasta agotar el presupuesto de tiempo.
Cada dia valido se guarda en el momento; lo que falla conserva lo ultimo valido.
Los dias que sigan faltando se buscan en SMARD.de (solo dias completos; el
documento del dia lo indica en "source").
Solo biblioteca estandar.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA = 1
API = "https://api.energy-charts.info/price"
LICENSE = {"name": "CC BY 4.0", "url": "https://creativecommons.org/licenses/by/4.0/"}
SOURCE = {
    "name": "Energy-Charts.info (Fraunhofer ISE)",
    "url": "https://www.energy-charts.info",
    "data_origin": "Bundesnetzagentur | SMARD.de",
}
ZONES = {
    "DE": {"bzn": "DE-LU", "tz": "Europe/Berlin", "smard": 4169},
    "AT": {"bzn": "AT", "tz": "Europe/Vienna", "smard": 4170},
    "NL": {"bzn": "NL", "tz": "Europe/Amsterdam", "smard": 256},
    "PL": {"bzn": "PL", "tz": "Europe/Warsaw", "smard": 257},
}
SMARD = "https://www.smard.de/app/chart_data"
SMARD_SOURCE = {
    "name": "SMARD.de (Bundesnetzagentur)",
    "url": "https://www.smard.de",
    "data_origin": "Bundesnetzagentur | SMARD.de",
}
SMARD_TIMEOUT = 20  # s
SMARD_BUDGET = 90  # s, aparte de BUDGET
SMARD_PAUSE = 1  # s entre peticiones a SMARD
KEEP_DAYS = 40
PAUSE = 35  # s entre el fin de una peticion y la siguiente (limite 2/min)
TIMEOUT = 45  # s; el origen corta con 504 a los 30 s
BUDGET = 600  # s para toda la descarga (el job tiene timeout-minutes: 20)
PUBLISHED_AT = dtime(12, 45)  # hora local desde la que puede existir manana
PRICE_MIN, PRICE_MAX = -1000.0, 5000.0  # EUR/MWh


def now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FetchError(RuntimeError):
    def __init__(self, msg: str, code):
        super().__init__(msg)
        self.code = code  # codigo HTTP o nombre de la excepcion, para el registro


class RateLimited(FetchError):
    def __init__(self, msg: str, retry_after: int):
        super().__init__(msg, 429)
        self.retry_after = retry_after


def fetch(bzn: str, start: date, end: date, opener=urllib.request.urlopen) -> dict:
    """Un solo intento; los reintentos y las pausas los decide main()."""
    url = f"{API}?bzn={bzn}&start={start.isoformat()}&end={end.isoformat()}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "luz-prices-cache/1 (TLL Developers; github.com/TLLDevelopers/luz-prices)"},
    )
    try:
        with opener(req, timeout=TIMEOUT) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}
        if e.code == 429:
            try:
                wait = int(e.headers.get("Retry-After") or 61)
            except (AttributeError, ValueError):
                wait = 61
            raise RateLimited(f"fetch {bzn}: {e}", max(61, wait)) from e
        raise FetchError(f"fetch {bzn}: {e}", e.code) from e
    except Exception as e:  # red, JSON roto, timeout
        raise FetchError(f"fetch {bzn}: {e}", type(e).__name__) from e


def validate(raw: dict) -> tuple[list, list]:
    """Devuelve (tiempos, precios) validados o lanza ValueError."""
    if not isinstance(raw, dict) or not raw:
        raise ValueError("respuesta vacia o no es un objeto")
    lic = str(raw.get("license_info", ""))
    if "CC BY 4.0" not in lic:
        raise ValueError(f"licencia no apta: {lic!r}")
    unit = str(raw.get("unit", ""))
    if unit and "MWh" not in unit:
        raise ValueError(f"unidad inesperada: {unit!r}")
    t, p = raw.get("unix_seconds"), raw.get("price")
    if not isinstance(t, list) or not isinstance(p, list):
        raise ValueError("faltan series")
    if len(t) != len(p):
        raise ValueError("series de distinta longitud")
    for i, (ts, v) in enumerate(zip(t, p)):
        if not isinstance(ts, int) or (i and ts <= t[i - 1]):
            raise ValueError("tiempos no crecientes")
        if v is not None and (not isinstance(v, (int, float)) or not PRICE_MIN <= v <= PRICE_MAX):
            raise ValueError(f"precio fuera de rango: {v!r}")
    return t, p


def split_days(t: list, p: list, tz: ZoneInfo) -> dict:
    days: dict = {}
    for ts, v in zip(t, p):
        if v is None:
            continue
        d = datetime.fromtimestamp(ts, tz).date().isoformat()
        a, b = days.setdefault(d, ([], []))
        a.append(ts)
        b.append(v)
    return days


def day_doc(code: str, d: str, ts: list, pr: list, fetched: str, source: dict = SOURCE) -> dict:
    step = (ts[1] - ts[0]) // 60 if len(ts) > 1 else 60
    return {
        "schema_version": SCHEMA,
        "zone": code,
        "bidding_zone": ZONES[code]["bzn"],
        "date": d,
        "timezone": ZONES[code]["tz"],
        "unit": "EUR/MWh",
        "resolution_minutes": step,
        "slots": len(ts),
        "unix_seconds": ts,
        "price": pr,
        "fetched_at": fetched,
        "source": source,
        "license": LICENSE,
        "modified": "Split by local calendar day; otherwise unmodified.",
    }


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


def expected_slots(day: date, tz: ZoneInfo, step: int) -> int:
    """Tramos de un dia local completo (92/96/100 en cuartos de hora)."""
    a, b = (datetime.combine(d, dtime(), tz).timestamp() for d in (day, day + timedelta(days=1)))
    return int(b - a) // (step * 60)


def is_complete(path: Path, day: date, tz: ZoneInfo) -> bool:
    doc = read_json(path)
    try:
        return doc["slots"] >= expected_slots(day, tz, doc["resolution_minutes"])
    except Exception:
        return False


def oldest_first(codes, root: Path) -> list:
    """Ordena las zonas: primero la que tiene los datos mas antiguos."""
    def key(code):
        idx = read_json(root / "v1" / code / "index.json") or {}
        return (idx.get("last_data_date") or "", idx.get("fetched_at") or "")
    return sorted(codes, key=key)


def expected_days(code: str, now: datetime) -> list:
    """Hoy y, desde la hora de publicacion, manana: lo que ya deberia estar."""
    local = now.astimezone(ZoneInfo(ZONES[code]["tz"]))
    today = local.date()
    return [today, today + timedelta(days=1)] if local.time() >= PUBLISHED_AT else [today]


def plan(root: Path, now: datetime) -> list:
    """Cola de (zona, dia) pendientes: hoy, manana y huecos recientes primero."""
    queue = []
    for rank, code in enumerate(oldest_first(ZONES, root)):
        tz = ZoneInfo(ZONES[code]["tz"])
        today = now.astimezone(tz).date()
        days = [today - timedelta(days=n) for n in range(1, KEEP_DAYS + 1)] + expected_days(code, now)
        for day in days:
            if is_complete(root / "v1" / code / f"{day}.json", day, tz):
                continue
            if day == today:
                key = (0, 0, rank)
            elif day > today:
                key = (1, 0, rank)
            else:
                key = (2, -day.toordinal(), rank)
            queue.append((key, code, day))
    return [(code, day) for _, code, day in sorted(queue)]


def save_days(code: str, root: Path, raw: dict, fetched: str) -> list:
    """Valida la respuesta y guarda sus dias. Devuelve los dias recibidos."""
    t, p = validate(raw)
    days = split_days(t, p, ZoneInfo(ZONES[code]["tz"]))
    for d, (ts, pr) in days.items():
        path = root / "v1" / code / f"{d}.json"
        prev = read_json(path)
        if prev and prev.get("slots", 0) > len(ts):
            continue  # no sustituir un dia completo por uno con menos tramos
        if prev and prev.get("unix_seconds") == ts and prev.get("price") == pr:
            continue
        write_json(path, day_doc(code, d, ts, pr, fetched))
    return list(days)


def request_day(code: str, day: date, root: Path, now: datetime, fetcher, clock) -> dict:
    """Una peticion. Devuelve el resultado y escribe la linea de registro."""
    res = {"ok": False, "error": None, "retry": False, "retry_after": 0}
    begin = clock()
    status, note = 200, ""
    try:
        raw = fetcher(ZONES[code]["bzn"], day, day)
        if not raw:
            status = 404
        got = save_days(code, root, raw, iso(now)) if raw else []
        res["ok"] = True  # el origen ha contestado, aunque no tenga el dia
        today = now.astimezone(ZoneInfo(ZONES[code]["tz"])).date()
        if day.isoformat() not in got and day <= today:
            res["error"] = f"upstream returned no content for {day}"
            note = " sin datos"
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"[:300]
        res["retry"] = isinstance(e, RuntimeError)  # red; una respuesta no valida no se repite
        res["retry_after"] = getattr(e, "retry_after", 0)
        status = getattr(e, "code", status)
        note = f" {res['error']}"
    print(f"REQ zone={code} day={day} code={status} secs={clock() - begin:.1f}{note}", flush=True)
    return res


def http_json(url: str, opener=urllib.request.urlopen):
    req = urllib.request.Request(url, headers={"User-Agent": "luz-prices-cache/1 (TLL Developers)"})
    with opener(req, timeout=SMARD_TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def smard_day(code: str, day: date, series: dict, root: Path, fetched: str) -> bool:
    """Guarda el dia si SMARD lo tiene completo y pasa la misma validacion."""
    tz = ZoneInfo(ZONES[code]["tz"])
    first = int(datetime.combine(day, dtime(), tz).timestamp())
    ts = [first + 900 * i for i in range(expected_slots(day, tz, 15))]
    if any(series.get(t) is None for t in ts):
        return False
    t, p = validate({"license_info": "CC BY 4.0", "unit": "EUR/MWh",
                     "unix_seconds": ts, "price": [series[x] for x in ts]})
    write_json(root / "v1" / code / f"{day}.json",
               day_doc(code, day.isoformat(), t, p, fetched, SMARD_SOURCE))
    return True


def smard_fill(root: Path, now: datetime, get=http_json, clock=time.monotonic, sleep=time.sleep) -> dict:
    """Respaldo para lo que siga faltando. Nunca lanza. Devuelve {zona: {dias}}."""
    deadline = clock() + SMARD_BUDGET
    done: dict = {}
    asked = False

    def request(code: str, name: str):
        nonlocal asked
        if clock() + SMARD_TIMEOUT > deadline:
            raise TimeoutError("presupuesto de SMARD agotado")
        if asked:
            sleep(SMARD_PAUSE)
        asked = True
        begin = clock()
        status = "error"
        try:
            data = get(f"{SMARD}/{ZONES[code]['smard']}/DE/{name}.json")
            status = 200
            return data
        except Exception as e:
            status = getattr(e, "code", type(e).__name__)
            raise
        finally:
            print(f"SMARD REQ zone={code} file={name} code={status} secs={clock() - begin:.1f}", flush=True)

    try:
        missing: dict = {}
        for code, day in plan(root, now):
            missing.setdefault(code, []).append(day)
    except Exception as e:
        print(f"SMARD omitido: {type(e).__name__}: {e}", flush=True)
        return done
    for code, days in missing.items():
        try:
            tz = ZoneInfo(ZONES[code]["tz"])
            weeks = request(code, "index_quarterhour")["timestamps"]  # inicio de semana, ms
            cache: dict = {}
            for day in days:
                a, b = (datetime.combine(d, dtime(), tz).timestamp() * 1000
                        for d in (day, day + timedelta(days=1)))
                series: dict = {}
                for i, w in enumerate(weeks):
                    if w >= b or (i + 1 < len(weeks) and weeks[i + 1] <= a):
                        continue
                    if w not in cache:
                        data = request(code, f"{ZONES[code]['smard']}_DE_quarterhour_{w}")
                        cache[w] = {ms // 1000: v for ms, v in data["series"]}
                    series.update(cache[w])
                if smard_day(code, day, series, root, iso(now)):
                    done.setdefault(code, set()).add(day)
                    print(f"SMARD OK zone={code} day={day}", flush=True)
                else:
                    print(f"SMARD sin dia completo zone={code} day={day}", flush=True)
        except Exception as e:
            print(f"SMARD fallo zone={code}: {type(e).__name__}: {e}"[:300], flush=True)
    return done


def write_index(code: str, root: Path, now: datetime, fetched: bool, errors: dict, pending: bool,
                fresh: bool) -> dict:
    cfg = ZONES[code]
    tz = ZoneInfo(cfg["tz"])
    zdir = root / "v1" / code
    today = now.astimezone(tz).date()
    limite = (today - timedelta(days=KEEP_DAYS)).isoformat()
    for f in zdir.glob("????-??-??.json"):
        if f.stem < limite:
            f.unlink()
    dates = sorted(f.stem for f in zdir.glob("????-??-??.json"))
    idx = read_json(zdir / "index.json") or {}
    idx.update({"schema_version": SCHEMA, "zone": code, "bidding_zone": cfg["bzn"],
                "timezone": cfg["tz"], "checked_at": iso(now), "license": LICENSE, "source": SOURCE})
    if fresh:
        # La app solo usa su respaldo si fetched_at envejece: no avanza si hoy o
        # manana han fallado, aunque se hayan rellenado huecos antiguos.
        idx["fetched_at"] = iso(now)
    if errors:
        idx["last_error"] = list(errors.values())[-1]
    elif fetched or not pending:
        idx["last_error"] = None  # si no hubo tiempo de pedir nada se conserva
    idx.setdefault("last_error", None)
    idx["dates"] = dates
    idx["last_data_date"] = dates[-1] if dates else None
    idx["tomorrow_available"] = (today + timedelta(days=1)).isoformat() in dates
    fa = idx.get("fetched_at")
    age = None
    if fa:
        ft = datetime.strptime(fa, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age = round((now - ft).total_seconds() / 3600, 2)
    idx["age_hours"] = age
    # "ok" = la zona tiene los precios de hoy, se haya pedido algo o no.
    idx["status"] = "ok" if today.isoformat() in dates else "stale"
    if dates:
        write_json(zdir / "index.json", idx)
    return idx


def download(root: Path, now: datetime, fetcher=fetch, clock=time.monotonic, sleep=time.sleep,
             smard=http_json) -> dict:
    """Pide lo que falta, repesca lo fallido mientras quede tiempo y escribe los indices."""
    deadline = clock() + BUDGET
    queue = plan(root, now)
    planned = {code for code, _ in queue}
    fetched: set = set()
    errors: dict = {c: {} for c in ZONES}  # zona -> {dia: error sin resolver}
    answered: set = set()  # (zona, dia) contestados por el origen, con datos o sin ellos
    ready = None  # instante a partir del cual se puede hacer otra peticion
    while queue:
        failed = []
        for code, day in queue:
            wait = 0 if ready is None else max(0, ready - clock())
            if clock() + wait + TIMEOUT > deadline:
                failed = []
                break
            if wait:
                sleep(wait)
            res = request_day(code, day, root, now, fetcher, clock)
            ready = clock() + max(PAUSE, res["retry_after"])
            if res["ok"]:
                fetched.add(code)
                answered.add((code, day))
            errors[code].pop(day, None)
            if res["error"]:
                errors[code][day] = res["error"]
            if res["retry"]:
                failed.append((code, day))
        queue = failed
    for code, days in smard_fill(root, now, smard, clock, sleep).items():
        fetched.add(code)
        for day in days:
            errors[code].pop(day, None)
    fresh = {c: all((c, d) in answered or (root / "v1" / c / f"{d}.json").exists()
                    for d in expected_days(c, now)) for c in ZONES}
    return {c: write_index(c, root, now, c in fetched, errors[c], c in planned, fresh[c]) for c in ZONES}


def main(root: str = "site") -> int:
    rootp = Path(root)
    now = now_utc()
    zones = download(rootp, now)
    keys = ("status", "fetched_at", "age_hours", "last_data_date", "tomorrow_available", "last_error")
    write_json(rootp / "v1" / "status.json", {
        "schema_version": SCHEMA, "generated_at": iso(now), "license": LICENSE, "source": SOURCE,
        "zones": {c: {k: z.get(k) for k in keys} for c, z in zones.items()},
    })
    for c, z in zones.items():
        if z["status"] != "ok" or z.get("last_error"):
            print(f"WARN {c}: status={z['status']} error={z.get('last_error')}", file=sys.stderr)
    return 0  # se conserva lo valido; la alerta la da check_tomorrow.py


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
