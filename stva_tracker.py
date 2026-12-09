# test
line2#!/usr/bin/env python3
"""
Tracker für freie Fahrprüfungstermine beim Strassenverkehrsamt Zürich.

Meldet sich mit deinen Zugangsdaten im Terminplaner an, schaut nach freien
Terminen (nur lesen, es wird nie etwas gebucht) und schickt dir eine
Push-Nachricht über ntfy, sobald ein neuer Termin frei wird.

Nur Python-Standardbibliothek, keine Installation nötig (Python 3.9+).

Einstellungen stehen in der Datei stva.env neben diesem Skript
(Vorlage: stva.env.example) oder in Umgebungsvariablen.
"""
import argparse
import datetime as dt
import http.cookiejar
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Zurich")
except Exception:  # tzdata fehlt (z. B. Windows ohne tzdata)
    TZ = None

HERE = Path(__file__).resolve().parent
WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]
PORTAL_LINK = "https://portal.stva.zh.ch/ecari-dispoweb/ui/app/init/#/conduite/prive/login"


class FatalError(Exception):
    """Fehler, bei dem Weitermachen keinen Sinn hat (z. B. falsche Zugangsdaten)."""


class ApiError(Exception):
    pass


def load_env_file(path):
    """Liest KEY=VALUE-Zeilen. Bereits gesetzte Umgebungsvariablen haben Vorrang."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def log(msg):
    print(f"[{dt.datetime.now().strftime('%d.%m. %H:%M:%S')}] {msg}", flush=True)


class Portal:
    def __init__(self, base_url, halter, geburtsdatum):
        self.base = base_url.rstrip("/")
        self.halter = halter
        self.geburtsdatum = geburtsdatum
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def _xsrf(self):
        for c in self.jar:
            if c.name == "XSRF-TOKEN":
                return c.value
        return None

    def call(self, method, path, body=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        token = self._xsrf()
        if token:
            headers["X-XSRF-TOKEN"] = token
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise ApiError(f"{method} {path} -> HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ApiError(f"{method} {path} -> {e}") from None
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            raise ApiError(f"{method} {path} -> keine gültige JSON-Antwort") from None

    def login(self):
        params = self.call("GET", "/param/load")
        if (params.get("captchaParam") or {}).get("conduitePublic"):
            raise FatalError("Das Portal verlangt jetzt ein Captcha beim Login. "
                             "Automatisches Anmelden ist dann nicht mehr möglich.")
        try:
            self.call("POST", "/login/loginConduitePrive/de",
                      {"noRegistre": self.halter, "dateNaissance": self.geburtsdatum, "captcha": None})
        except ApiError as e:
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                raise FatalError("Login abgelehnt (Halter-Nummer oder Geburtsdatum falsch, "
                                 "oder der Zugang ist gesperrt).") from None
            raise

    def prepare(self, kategorie):
        cats = self.call("GET", "/personne/listCatPossible")
        if not isinstance(cats, list) or not cats:
            raise FatalError("Für dein Konto ist keine Prüfungskategorie freigeschaltet.")
        cat = next((c for c in cats if c.get("idCategorie") == kategorie), cats[0]) if kategorie else cats[0]
        info = {
            "idGroupeExamen": "EXAMENCONDUITE",
            "idCategorie": cat["idCategorie"],
            "idTypeExamen": cat["idTypeExamen"],
            "idGenreExamen": cat["idGenreExamen"],
        }
        # Wie im Portal: "Neuer Termin" starten (legt nur eine Sitzung an, bucht nichts).
        self.call("POST", "/rendez-vous/action", {
            "idGroupeExamen": info["idGroupeExamen"], "action": "new",
            "cat": info["idCategorie"], "genre": info["idGenreExamen"], "type": info["idTypeExamen"],
        })
        return info

    def locations(self, info):
        res = self.call("POST", "/lieu-examen/listeLieu", {"typeCategorieLieuDispo": info, "rendezVous": None})
        return res if isinstance(res, list) else []

    def week(self, info, lieu, date_base):
        iso = date_base.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
            f"{date_base.microsecond // 1000:03d}Z"
        body = {"typeCategorieLieuDispo": dict(info, idLieuExamen=lieu, dateBase=iso)}
        res = self.call("POST", "/lieu-examen/listeJourHeureLibre", body)
        if res.get("retCode") not in (None, "0000"):
            raise ApiError(f"Portal meldet retCode {res.get('retCode')}: {res.get('retMessage')}")
        return res


def parse_slot(item):
    """Gibt (sortierschlüssel, lesbarer Text) zurück."""
    try:
        jour = item["jour"]
        if isinstance(jour, (int, float)):
            day = dt.datetime.fromtimestamp(jour / 1000, tz=TZ) if TZ else dt.datetime.fromtimestamp(jour / 1000)
        else:
            day = dt.datetime.fromisoformat(str(jour).replace("Z", "+00:00"))
            if TZ:
                day = day.astimezone(TZ)
        h, m = int(item.get("heure", 0)), int(item.get("minute", 0))
        text = f"{WEEKDAYS[day.weekday()]} {day.strftime('%d.%m.%Y')} {h:02d}:{m:02d}"
        return (day.strftime("%Y-%m-%d"), h, m), text
    except Exception:
        raw = json.dumps(item, ensure_ascii=False, sort_keys=True)
        return ("~", 0, 0), raw


def scan(portal, info, lieu_ids, pause=0.4):
    """Liefert {schlüssel: text} aller aktuell freien Termine."""
    found = {}
    now = dt.datetime.now(dt.timezone.utc)
    for lieu in lieu_ids:
        base = now
        for _ in range(40):  # Sicherheitsgrenze
            res = portal.week(info, lieu, base)
            for item in res.get("listeJourHeureLibreDispo") or []:
                sk, text = parse_slot(item)
                found[f"{lieu}|{sk[0]}|{sk[1]:02d}:{sk[2]:02d}|{text}"] = (lieu, sk, text)
            nxt = base + dt.timedelta(days=7)
            min_ms, max_ms = res.get("minDate"), res.get("maxDate")
            if min_ms and nxt.timestamp() * 1000 < min_ms:
                nxt = dt.datetime.fromtimestamp(min_ms / 1000, tz=dt.timezone.utc)
            if (max_ms and nxt.timestamp() * 1000 > max_ms) or res.get("nextWeek") is False:
                break
            base = nxt
            time.sleep(pause)
        time.sleep(pause)
    return found


def notify(server, topic, title, message, priority="high", click=PORTAL_LINK):
    req = urllib.request.Request(
        f"{server.rstrip('/')}/{topic}", data=message.encode("utf-8"), method="POST",
        headers={"Title": title, "Priority": priority, "Tags": "car", "Click": click},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def load_state(path):
    try:
        return set(json.loads(path.read_text(encoding="utf-8")).get("seen", []))
    except Exception:
        return set()


def save_state(path, seen):
    path.write_text(json.dumps({"seen": sorted(seen)}, ensure_ascii=False, indent=1), encoding="utf-8")


def run_check(cfg, state_path):
    portal = Portal(cfg["base"], cfg["halter"], cfg["geburt"])
    portal.login()
    info = portal.prepare(cfg["kategorie"])
    wanted = cfg["orte"]
    if wanted == ["ALL"]:
        wanted = [l["idLieuExamen"] for l in portal.locations(info)] or ["AL"]
    found = scan(portal, info, wanted)

    seen = load_state(state_path)
    new = {k: v for k, v in found.items() if k not in seen}
    # Nur aktuell freie merken: verschwindet ein Termin und taucht später wieder auf
    # (z. B. wieder abgesagt), gibt es erneut eine Nachricht.
    save_state(state_path, set(found))

    log(f"{len(found)} freie Termine gefunden, davon {len(new)} neu "
        f"(Orte: {', '.join(wanted)}).")
    if new:
        lines = [f"{v[2]} ({v[0]})" for _, v in sorted(new.items(), key=lambda kv: (kv[1][1], kv[1][0]))]
        shown = lines[:10]
        if len(lines) > 10:
            shown.append(f"... und {len(lines) - 10} weitere")
        notify(cfg["ntfy_server"], cfg["ntfy_topic"],
               "Freier Pruefungstermin!", "\n".join(shown))
        log("Nachricht gesendet.")
    return len(found)


def build_config():
    load_env_file(HERE / "stva.env")
    cfg = {
        "base": os.environ.get("STVA_BASE_URL", "https://portal.stva.zh.ch/ecari-dispoweb"),
        "halter": os.environ.get("STVA_HALTER", "").strip(),
        "geburt": os.environ.get("STVA_GEBURTSDATUM", "").strip(),
        "ntfy_server": os.environ.get("NTFY_SERVER", "https://ntfy.sh"),
        "ntfy_topic": os.environ.get("NTFY_TOPIC", "").strip(),
        "orte": [o.strip().upper() for o in os.environ.get("STVA_ORTE", "AL").split(",") if o.strip()],
        "kategorie": os.environ.get("STVA_KATEGORIE", "").strip().upper() or None,
        "interval": max(5.0, float(os.environ.get("STVA_INTERVAL_MIN", "10"))),
    }
    return cfg


def main():
    ap = argparse.ArgumentParser(description="Tracker für freie Fahrprüfungstermine (ZH)")
    ap.add_argument("--once", action="store_true", help="nur einmal prüfen und beenden")
    ap.add_argument("--test-notify", action="store_true", help="nur eine Test-Nachricht senden")
    args = ap.parse_args()
    cfg = build_config()

    if not cfg["ntfy_topic"]:
        sys.exit("NTFY_TOPIC fehlt (siehe stva.env.example).")
    if args.test_notify:
        notify(cfg["ntfy_server"], cfg["ntfy_topic"], "Test", "Der Termin-Tracker kann dir Nachrichten schicken.",
               priority="default")
        log("Test-Nachricht gesendet.")
        return
    if not cfg["halter"] or not cfg["geburt"]:
        sys.exit("STVA_HALTER und STVA_GEBURTSDATUM fehlen (siehe stva.env.example).")

    state_path = HERE / "stva_state.json"
    failures, warned = 0, False
    log(f"Tracker gestartet (Orte: {', '.join(cfg['orte'])}, alle ca. {cfg['interval']:.0f} Min.).")
    while True:
        try:
            run_check(cfg, state_path)
            failures, warned = 0, False
        except FatalError as e:
            log(f"Abbruch: {e}")
            try:
                notify(cfg["ntfy_server"], cfg["ntfy_topic"], "Termin-Tracker gestoppt", str(e), priority="default")
            except Exception:
                pass
            sys.exit(1)
        except (ApiError, urllib.error.URLError, OSError) as e:
            failures += 1
            log(f"Fehler ({failures}): {e}")
            if failures >= 5 and not warned:
                warned = True
                try:
                    notify(cfg["ntfy_server"], cfg["ntfy_topic"], "Termin-Tracker hat Probleme",
                           f"{failures} Abfragen in Folge fehlgeschlagen: {e}", priority="default")
                except Exception:
                    pass
        if args.once:
            return
        wait = cfg["interval"] * 60 * random.uniform(0.85, 1.15)
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nBeendet.")
