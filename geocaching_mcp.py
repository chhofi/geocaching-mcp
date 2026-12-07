"""
Geocaching MCP (Prototyp)

Nutzt die interne Web-API von geocaching.com mit der Login-Session des eigenen Accounts.
Ablauf: Login-Fenster -> Session-Cookie wird lokal gespeichert -> /account/oauth/token
        -> Bearer-Token (ca. 1 h gültig) -> /api/proxy/web/...
Einige Daten kommen nur mit dem Session-Cookie (tRPC unter /api/live/v1/trpc, Logbuch,
Cache-Seite). Beides läuft über denselben gedrosselten Client.

Einrichtung (einmalig):
    pip install mcp httpx playwright
    playwright install chromium
    python geocaching_mcp.py login     # öffnet das Login-Fenster, danach schließt es sich selbst

Claude Desktop / Claude Code Konfiguration:
    "geocaching": {
      "command": "python",
      "args": ["/pfad/zu/geocaching_mcp.py"]
    }

Läuft die Session ab, öffnet sich das Login-Fenster beim nächsten Aufruf automatisch
(oder per Tool "anmelden"). Passwort wird nie gespeichert, nur die Session-Cookies in
~/.geocaching-mcp/session.json (nur für dich lesbar).

Hinweis: inoffizielle, undokumentierte Endpunkte. Bewusst gedrosselt (max. 1 Request/Sekunde).
Lesende Tools ändern nichts. Schreibende Tools (Listen, Log-Entwürfe, Logs, Trackable-Logs)
arbeiten zweistufig: Der erste Aufruf zeigt nur eine Vorschau und einen Bestätigungscode; erst ein
zweiter Aufruf mit genau diesem Code führt die Aktion aus.
"""

import os
import re
import sys
import json
import time
import hashlib
import html as htmllib
import asyncio
import urllib.parse
from datetime import date, timedelta
from pathlib import Path

import httpx
try:  # mcp >= 2.x
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

BASE = "https://www.geocaching.com"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
MIN_INTERVAL = 1.0  # Sekunden zwischen Requests
LOGIN_TIMEOUT = 300  # Sekunden, die das Login-Fenster wartet
TRPC_BATCH = 20  # Listings pro tRPC-Anfrage
TRPC_BATCH_PAUSE = 1.0  # zusätzliche Pause zwischen tRPC-Batches (zum Grundabstand von 1 s)
RETRY_DELAYS = (5.0, 15.0, 30.0)  # Pausen bei HTTP 429
RATE_LIMIT_MSG = "Rate-Limit von geocaching.com (Listing-Kontingent erschöpft), später erneut versuchen"

DATA_DIR = Path(os.environ.get("GC_MCP_DIR", Path.home() / ".geocaching-mcp"))
SESSION_FILE = DATA_DIR / "session.json"
PROFILE_DIR = DATA_DIR / "browser-profile"
GPX_DIR = Path(os.environ.get("GC_GPX_DIR", Path.home() / "Downloads"))

CACHE_TYPES = {
    2: "Traditional", 3: "Multi", 4: "Virtual", 5: "Letterbox", 6: "Event",
    8: "Mystery", 11: "Webcam", 12: "Locationless", 13: "CITO", 137: "EarthCache",
    453: "Mega-Event", 1304: "GPS Adventures Exhibit", 1858: "Wherigo",
    3653: "Community Celebration", 3773: "Geocaching HQ", 3774: "HQ Celebration",
    4738: "HQ Block Party", 7005: "Giga-Event",
}
CONTAINERS = {1: "nicht angegeben", 2: "Micro", 3: "Regular", 4: "Large", 5: "Virtual", 6: "Other", 8: "Small"}
STATUS = {0: "aktiv", 1: "deaktiviert", 2: "archiviert"}

TYPE_ALIASES = {
    "tradi": 2, "traditional": 2, "multi": 3, "virtual": 4, "virtuell": 4, "letterbox": 5,
    "event": 6, "mystery": 8, "unknown": 8, "rätsel": 8, "webcam": 11, "cito": 13,
    "earthcache": 137, "earth": 137, "mega": 453, "mega-event": 453, "wherigo": 1858,
    "community celebration": 3653, "giga": 7005, "giga-event": 7005,
}
SIZE_ALIASES = {
    "nicht angegeben": 1, "unbekannt": 1, "micro": 2, "mikro": 2, "regular": 3, "normal": 3,
    "large": 4, "groß": 4, "gross": 4, "virtual": 5, "virtuell": 5, "other": 6, "andere": 6,
    "small": 8, "klein": 8,
}


# ---------------------------------------------------------------- Login / Session

def load_cookie() -> str | None:
    if os.environ.get("GC_COOKIE"):
        return os.environ["GC_COOKIE"]
    if SESSION_FILE.exists():
        return json.loads(SESSION_FILE.read_text()).get("cookie")
    return None


def save_cookie(cookie: str, username: str | None):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    SESSION_FILE.write_text(json.dumps({"cookie": cookie, "user": username, "saved": int(time.time())}))
    os.chmod(SESSION_FILE, 0o600)


async def interactive_login() -> str:
    """Öffnet ein Browserfenster mit der Login-Seite, wartet auf erfolgreichen Login und speichert die Session."""
    from playwright.async_api import async_playwright

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=False, viewport={"width": 520, "height": 760},
            args=["--app=" + BASE + "/account/signin?ReturnUrl=/account/settings/profile"],
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        if "signin" not in page.url:
            await page.goto(BASE + "/account/signin?ReturnUrl=/account/settings/profile")

        deadline = time.time() + LOGIN_TIMEOUT
        token = None
        while time.time() < deadline:
            await asyncio.sleep(1.5)
            if not ctx.pages:
                raise RuntimeError("Login-Fenster wurde geschlossen.")
            # Erfolgreich eingeloggt, sobald der Token-Endpunkt ein Token liefert
            r = await ctx.request.get(BASE + "/account/oauth/token", max_redirects=0, fail_on_status_code=False)
            if r.status == 200:
                try:
                    token = (await r.json()).get("access_token")
                except Exception:
                    token = None
                if token:
                    break
        if not token:
            await ctx.close()
            raise RuntimeError("Login nicht abgeschlossen (Zeit abgelaufen).")

        cookies = await ctx.cookies(BASE)
        cookie = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        username = None
        try:
            username = await page.evaluate("window.chromeSettings?.username || window.serverParameters?.['user:info']?.username || null")
        except Exception:
            pass
        await ctx.close()

    save_cookie(cookie, username)
    return username or "unbekannt"


# ---------------------------------------------------------------- API-Client

class SessionExpired(Exception):
    pass


class GCClient:
    def __init__(self):
        self.http = httpx.AsyncClient(
            base_url=BASE,
            headers={"User-Agent": UA, "Accept": "application/json"},
            follow_redirects=False, timeout=30,
        )
        self.token: str | None = None
        self.token_exp = 0.0
        self._last = 0.0
        self._lock = asyncio.Lock()
        self._me: dict | None = None
        self._log_tokens: dict[str, str] = {}

    async def _throttle(self):
        wait = self._last + MIN_INTERVAL - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.monotonic()

    async def _send(self, path: str, params: dict | None, headers: dict, follow: bool = False) -> httpx.Response:
        """Gedrosselter Request; bei 429 (Rate-Limit) wird mit wachsender Pause bis zu 3x wiederholt."""
        for delay in RETRY_DELAYS + (None,):
            await self._throttle()
            r = await self.http.get(path, params=params, headers=headers, follow_redirects=follow)
            if r.status_code != 429 or delay is None:
                return r
            try:
                delay = max(delay, float(r.headers.get("retry-after", 0)))
            except ValueError:
                pass
            await asyncio.sleep(delay)
        return r

    async def _fetch_token(self) -> bool:
        cookie = load_cookie()
        if not cookie:
            return False
        await self._throttle()
        r = await self.http.get("/account/oauth/token", headers={"Cookie": cookie})
        if r.status_code != 200:  # 302 = nicht eingeloggt, 500 = kaputter Cookie
            return False
        data = r.json()
        self.token = data["access_token"]
        self.token_exp = time.time() + int(data.get("expires_in", 3599))
        return True

    async def _get_token(self) -> str:
        if self.token and time.time() < self.token_exp - 60:
            return self.token
        if not await self._fetch_token():
            await interactive_login()  # Session fehlt oder abgelaufen: Login-Fenster öffnen
            if not await self._fetch_token():
                raise RuntimeError("Anmeldung fehlgeschlagen.")
        return self.token

    async def get(self, path: str, params: dict | None = None):
        """GET mit Bearer-Token (für /api/proxy/web/...)."""
        async with self._lock:
            for attempt in (1, 2):
                token = await self._get_token()
                r = await self._send(path, params, {"Authorization": f"Bearer {token}"})
                if r.status_code == 401 and attempt == 1:
                    self.token = None
                    continue
                r.raise_for_status()
                return r.json()

    async def get_web(self, path: str, params: dict | None = None, kind: str = "json", follow: bool = False):
        """GET mit Session-Cookie (tRPC, Logbuch, Cache-Seite, GPX). kind: json | text | bytes."""
        async with self._lock:
            for attempt in (1, 2):
                cookie = load_cookie()
                if not cookie:
                    await interactive_login()
                    cookie = load_cookie()
                headers = {"Cookie": cookie, "X-Requested-With": "XMLHttpRequest"}
                if kind == "text":
                    headers["Accept"] = "text/html,*/*"
                r = await self._send(path, params, headers, follow)
                final = str(r.url)
                expired = (r.status_code in (301, 302, 307) and "signin" in r.headers.get("location", "")) \
                    or "/account/signin" in final or r.status_code == 401
                if expired and attempt == 1:
                    await interactive_login()
                    self.token = None
                    continue
                if expired:
                    raise SessionExpired("Session abgelaufen, bitte neu anmelden.")
                if kind == "json":
                    r.raise_for_status()
                    return r.json()
                r.raise_for_status()
                return r.content if kind == "bytes" else r.text

    async def trpc(self, procedure: str, inputs: list[dict]) -> list:
        """Ruft eine tRPC-Prozedur gebündelt auf. Liefert je Eingabe die Daten oder {"fehler": ...}.
        Einträge, die am Rate-Limit (429) scheitern, werden nach einer Pause erneut angefragt."""
        out: list = [None] * len(inputs)
        todo = list(range(len(inputs)))
        for delay in (0.0,) + RETRY_DELAYS:
            if not todo:
                break
            if delay:
                await asyncio.sleep(delay)
            retry = []
            for i in range(0, len(todo), TRPC_BATCH):
                idx = todo[i:i + TRPC_BATCH]
                payload = json.dumps({str(n): inputs[j] for n, j in enumerate(idx)}, separators=(",", ":"))
                path = "/api/live/v1/trpc/" + ",".join([procedure] * len(idx)) + "?batch=1&input=" + urllib.parse.quote(payload)
                if i:  # zwischen großen Batches etwas mehr Abstand, sonst liefert der Server Lücken
                    await asyncio.sleep(TRPC_BATCH_PAUSE)
                try:
                    res = await self.get_web(path)
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 429:  # Kontingent erschöpft (auch nach Wiederholungen): abbrechen
                        for j in todo[i:]:
                            out[j] = {"fehler": "Rate-Limit (429), später erneut versuchen"}
                        return out
                    try:  # tRPC meldet Teilfehler mit 4xx, Body trotzdem auswerten
                        res = e.response.json()
                    except Exception:
                        raise e
                if not isinstance(res, list):
                    res = []
                nulls = 0
                for n, j in enumerate(idx):
                    item = res[n] if n < len(res) else {}
                    if "result" in item and item["result"].get("data") is not None:
                        out[j] = item["result"]["data"]
                        continue
                    if "result" in item or not item:
                        # Stilles Rate-Limit: HTTP 200, aber data=null. Kurze Wiederholungen helfen nicht.
                        out[j] = {"fehler": RATE_LIMIT_MSG}
                        nulls += 1
                        continue
                    err = item.get("error") or {}
                    msg = err.get("message", "unbekannt")
                    out[j] = {"fehler": msg}
                    if "429" in msg or (err.get("data") or {}).get("httpStatus") == 429:
                        retry.append(j)
                if nulls == len(idx):  # ganzer Batch leer: Kontingent aufgebraucht, Rest nicht mehr anfragen
                    for j in todo[i + len(idx):]:
                        out[j] = {"fehler": RATE_LIMIT_MSG}
                    return out
            todo = retry
        return out

    async def _csrf(self, refresh: bool = False) -> tuple[str, str]:
        """CSRF-Token + passendes Cookie (next-auth) für schreibende tRPC-Aufrufe."""
        if refresh or not getattr(self, "_csrf_pair", None):
            cookie = load_cookie()
            await self._throttle()
            r = await self.http.get("/api/auth/csrf", headers={"Cookie": cookie})
            r.raise_for_status()
            extra = "; ".join(s.split(";")[0] for s in r.headers.get_list("set-cookie"))
            self._csrf_pair = (r.json()["csrfToken"], cookie + ("; " + extra if extra else ""))
        return self._csrf_pair

    async def mutate(self, procedure: str, payload: dict):
        """Schreibender tRPC-Aufruf (POST). Liefert die Daten oder wirft RuntimeError mit der Servermeldung."""
        async with self._lock:
            for attempt in (1, 2):
                token, cookie = await self._csrf(refresh=attempt == 2)
                await self._throttle()
                r = await self.http.post(
                    f"/api/live/v1/trpc/{procedure}?batch=1",
                    headers={"Cookie": cookie, "csrf-token": token, "content-type": "application/json"},
                    content=json.dumps({"0": payload}),
                )
                if r.status_code == 403 and attempt == 1:
                    continue
                try:
                    item = r.json()[0]
                except Exception:
                    r.raise_for_status()
                    raise RuntimeError(f"Unerwartete Antwort ({r.status_code}).")
                if "result" in item:
                    return item["result"].get("data")
                err = item.get("error") or {}
                raise RuntimeError(f"{procedure}: {err.get('message', 'Fehler')} (HTTP {r.status_code})")

    async def me(self) -> dict:
        """Eigener Benutzer (Name, Referenzcode, publicGuid) aus den Server-Parametern."""
        if self._me is None:
            txt = await self.get_web("/play/serverparameters/params", kind="text")
            m = re.search(r"=\s*(\{.*\})\s*;?\s*$", txt, re.S)
            self._me = (json.loads(m.group(1)).get("user:info") if m else None) or {}
        return self._me


_client: GCClient | None = None


def client() -> GCClient:
    global _client
    if _client is None:
        _client = GCClient()
    return _client


# ---------------------------------------------------------------- Hilfsfunktionen

def _coords(c: dict | None) -> str | None:
    if not c or c.get("latitude") is None:
        return None
    return f"{c['latitude']:.6f}, {c['longitude']:.6f}"


def _distance_km(d) -> float | None:
    if not isinstance(d, str):
        return None
    m = re.match(r"([\d.]+)\s*(mi|ft|km|m)$", d.strip())
    if not m:
        return None
    v, u = float(m.group(1)), m.group(2)
    return round({"mi": v * 1.609344, "ft": v * 0.0003048, "km": v, "m": v / 1000}[u], 2)


def _clean(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None and v != [] and v != {}}


def _strip_html(s: str | None) -> str | None:
    if not s:
        return s
    s = re.sub(r"<br\s*/?>|</p>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return htmllib.unescape(s).strip()


def _cache(r: dict, attribute: bool = True) -> dict:
    """Vereinheitlicht die verschiedenen Cache-Formate (Suche, Preview, Details, Listen)."""
    gtype = r.get("geocacheType")
    if isinstance(gtype, dict):
        gtype = gtype.get("id")
    state = r.get("state") or {}
    status = STATUS.get(r.get("cacheStatus"), r.get("cacheStatus"))
    if status is None and state:
        status = "archiviert" if state.get("isArchived") else ("aktiv" if state.get("isAvailable") else "deaktiviert")
    owner = r.get("owner")
    if isinstance(owner, dict):
        owner = owner.get("username") or owner.get("userName")
    premium = r.get("premiumOnly")
    if premium is None:
        premium = state.get("isPremiumOnly")
    code = r.get("code") or r.get("referenceCode")
    out = {
        "code": code,
        "name": r.get("name"),
        "typ": CACHE_TYPES.get(gtype, gtype),
        "groesse": CONTAINERS.get(r.get("containerType"), r.get("containerType")),
        "schwierigkeit": r.get("difficulty") or None,
        "terrain": r.get("terrain") or None,
        "favoriten": r.get("favoritePoints"),
        "status": status,
        "premium": premium,
        "koordinaten": _coords(r.get("postedCoordinates")),
        "distanz_km": _distance_km(r.get("distance")),
        "richtung": r.get("bearing"),
        "versteckt": (r.get("placedDate") or "")[:10] or None,
        "zuletzt_gefunden": (r.get("lastFoundDate") or r.get("dateLastFound") or "")[:10] or None,
        "owner": owner,
        "trackables": r.get("trackableCount"),
        "region": r.get("region") or r.get("regionState"),
        "land": r.get("country"),
        "geotour": r.get("hasGeotour") or None,
        "von_mir_gefunden": r.get("userFound") if "userFound" in r else (bool(r["callerFoundDate"]) if "callerFoundDate" in r else None),
        "mein_fund_datum": (r.get("callerFoundDate") or "")[:10] or None,
        "von_mir_dnf": r.get("userDidNotFind"),
        "von_mir_favorisiert": r.get("userFavorited"),
        "eigene_notiz": r.get("hasNote") or None,
        "korrigierte_koordinaten": r.get("hasCorrectedCoordinates") or None,
        "url": f"{BASE}/geocache/{code}" if code else None,
    }
    if attribute and r.get("attributes"):
        out["attribute"] = [a["name"] if a.get("isApplicable", True) else "nicht: " + a["name"] for a in r["attributes"]]
    if out["schwierigkeit"] is not None and out["terrain"] is not None:
        out["D/T"] = f"{out['schwierigkeit']}/{out['terrain']}"
    return _clean(out)


def _activity(a: dict) -> dict:
    """Log aus Preview/tRPC (recentActivities)."""
    return _clean({
        "log": a.get("code"),
        "typ": LOG_TYPES.get(a.get("activityTypeId"), a.get("activityTypeId")),
        "datum": (a.get("logDate") or "")[:10] or None,
        "autor": (a.get("owner") or {}).get("username"),
        "text": _strip_html(a.get("text")),
    })


LOG_TYPES = {
    2: "Gefunden", 3: "Nicht gefunden", 4: "Notiz", 5: "Archiviert", 6: "Archiviert (endgültig)",
    7: "Benötigt Archivierung", 9: "Teilnahme geplant", 10: "Teilgenommen", 11: "Webcam-Foto",
    12: "Archivierung aufgehoben", 18: "Reviewer-Notiz", 22: "Deaktiviert", 23: "Aktiviert",
    24: "Veröffentlicht", 25: "Koordinaten geändert", 45: "Benötigt Wartung", 46: "Owner-Wartung",
    47: "Koordinaten aktualisiert", 68: "Reviewer-Notiz", 74: "Event angekündigt",
}


def _expand_range(v) -> str | None:
    """'1-3' -> '1,1.5,2,2.5,3'; '1,2' bleibt; Zahl -> Zahl."""
    if v is None or v == "":
        return None
    s = str(v).replace(" ", "")
    if "-" in s:
        lo, hi = (float(x) for x in s.split("-", 1))
        vals, x = [], lo
        while x <= hi + 1e-9:
            vals.append(x)
            x += 0.5
        return ",".join(f"{x:g}" for x in vals)
    return s


def _ids(values, aliases: dict) -> str | None:
    if not values:
        return None
    if isinstance(values, (str, int)):
        values = [values]
    ids = []
    for v in values:
        if isinstance(v, int) or str(v).isdigit():
            ids.append(int(v))
            continue
        key = str(v).strip().lower()
        if key not in aliases:
            raise ValueError(f"Unbekannter Wert '{v}'. Erlaubt: {', '.join(sorted(aliases))} oder numerische IDs.")
        ids.append(aliases[key])
    return ",".join(str(i) for i in dict.fromkeys(ids))


ATTRIBUTE_ALIASES = {
    "dogs": 1, "hunde": 1, "fee": 2, "gebühr": 2, "rappelling": 3, "abseilen": 3, "boat": 4, "boot": 4,
    "scuba": 5, "tauchen": 5, "kids": 6, "kinder": 6, "onehour": 7, "unter 1 stunde": 7, "scenic": 8,
    "aussicht": 8, "hiking": 9, "wandern": 9, "climbing": 10, "klettern": 10, "wading": 11, "watten": 11,
    "swimming": 12, "schwimmen": 12, "24/7": 13, "available 24/7": 13, "night": 14, "nachts": 14,
    "winter": 15, "poisonoak": 17, "dangerous animals": 18, "gefährliche tiere": 18, "ticks": 19,
    "zecken": 19, "mine": 20, "cliff": 21, "hunting": 22, "jagdgebiet": 22, "danger": 23, "gefahr": 23,
    "wheelchair": 24, "rollstuhl": 24, "parking": 25, "parkplatz": 25, "public transport": 26, "öpnv": 26,
    "water": 27, "trinkwasser": 27, "restrooms": 28, "toiletten": 28, "phone": 29, "telefon": 29,
    "picnic": 30, "picknick": 30, "camping": 31, "bicycles": 32, "fahrrad": 32, "motorcycles": 33,
    "quads": 34, "jeeps": 35, "snowmobiles": 36, "horses": 37, "pferde": 37, "campfires": 38,
    "thorns": 39, "dornen": 39, "stealth": 40, "unauffällig": 40, "stroller": 41, "kinderwagen": 41,
    "needs maintenance": 42, "livestock": 43, "weidetiere": 43, "flashlight": 44, "taschenlampe": 44,
    "truck driver": 46, "field puzzle": 47, "rätsel vor ort": 47, "uv": 48, "uv-lampe": 48,
    "snowshoes": 49, "ski": 50, "special tool": 51, "spezialwerkzeug": 51, "night cache": 52,
    "nachtcache": 52, "park and grab": 53, "abandoned structure": 54, "lost place": 54,
    "short hike": 55, "kurze wanderung": 55, "medium hike": 56, "long hike": 57, "lange wanderung": 57,
    "fuel": 58, "tankstelle": 58, "food": 59, "essen": 59, "wireless beacon": 60, "partnership": 61,
    "seasonal": 62, "saisonal": 62, "tourist": 63, "touristen": 63, "tree climbing": 64,
    "baumklettern": 64, "front yard": 65, "teamwork": 66, "geotour": 67, "bonus": 69,
    "power trail": 70, "challenge": 71, "solution checker": 72, "lösungsprüfer": 72,
}


def _filter_params(
    typen=None, groessen=None, schwierigkeit=None, terrain=None, min_favoriten=None,
    funde_ausblenden=False, eigene_ausblenden=False, name=None, attribute=None, versteckt_von=None,
    gefunden_von=None, nicht_gefunden_von=None, gelegt_nach=None, gelegt_vor=None, premium=None,
    deaktivierte=None, archivierte_einbeziehen=False, vergangene_events_ausblenden=False,
    mit_eigener_notiz=False, mit_korrigierten_koordinaten=False,
) -> dict:
    """Übersetzt die Filter in die URL-Parameter der Suche (gleich für Umkreis- und Routensuche)."""
    p = {
        "ct": _ids(typen, TYPE_ALIASES), "cs": _ids(groessen, SIZE_ALIASES),
        "d": _expand_range(schwierigkeit), "t": _expand_range(terrain),
        "fp": min_favoriten or None, "hf": 1 if funde_ausblenden else None,
        "ho": 1 if eigene_ausblenden else None, "cn": name,
        "att": _ids(attribute, ATTRIBUTE_ALIASES),
        "hb": versteckt_von, "fb": gefunden_von, "nfb": nicht_gefunden_von,
        "pad": gelegt_nach, "pbd": gelegt_vor,
        "sp": None if premium is None else int(premium),
        "sd": None if deaktivierte is None else int(deaktivierte),
        "sa": 1 if archivierte_einbeziehen else None,
        "epe": 1 if vergangene_events_ausblenden else None,
        "pn": 1 if mit_eigener_notiz else None,
        "cc": 1 if mit_korrigierten_koordinaten else None,
    }
    return {k: v for k, v in p.items() if v is not None}


async def _preview(code: str) -> dict:
    """Listing über tRPC (eigenes, großzügigeres Rate-Limit); Rückfall auf den Proxy-Endpunkt."""
    res = await client().trpc("web.geocache.preview", [{"referenceCode": code}])
    d = res[0] if res else None
    if d and "fehler" not in d:
        return d
    return await client().get(f"/api/proxy/web/search/geocachepreview/{code}")


async def _cache_page(code: str) -> str:
    """HTML der Cache-Seite (für Logbuch-Token, Log-Zahlen, Attribute)."""
    return await client().get_web(f"/geocache/{code}", kind="text", follow=True)


def _log_counts(page: str) -> dict:
    m = re.search(r'id="ctl00_ContentBody_lblFindCounts">(.*?)</span>', page, re.S)
    if not m:
        return {}
    counts = {}
    for title, n in re.findall(r'title="([^"]+)"\s*/>\s*([\d.,]+)', m.group(1)):
        counts[htmllib.unescape(title)] = int(re.sub(r"[.,]", "", n))
    return counts


def _page_attributes(page: str) -> list[str]:
    out = []
    for fname, title in re.findall(r'src="/images/attributes/([^"]+)\.(?:png|gif)"[^>]*title="([^"]*)"', page):
        if fname == "attribute-blank":
            continue
        t = htmllib.unescape(title)
        out.append(("nicht: " + t) if fname.endswith("-no") else t)
    return out


# ---------------------------------------------------------------- MCP-Tools

mcp = FastMCP("geocaching")


@mcp.tool()
async def anmelden() -> str:
    """Öffnet das Login-Fenster für geocaching.com und speichert die Session (z. B. bei Kontowechsel)."""
    user = await interactive_login()
    client().token = None
    client()._me = None
    return f"Angemeldet als {user}."


@mcp.tool()
async def ort_suchen(ort: str) -> dict:
    """Wandelt einen Ortsnamen oder eine Adresse in Koordinaten um (Geocoder von geocaching.com).
    Der Geocoder ist ungenau (z. B. 'Stuttgart Vaihingen' -> Vaihingen an der Enz); Ergebnis prüfen,
    im Zweifel lieber Koordinaten direkt an search_caches geben."""
    res = await client().trpc("web.search.geocode", [{"origin": ort}])
    r = res[0] if res else None
    if not r or "latitude" not in r:
        return {"fehler": "nichts gefunden", "ort": ort}
    return {"ort": ort, "latitude": r["latitude"], "longitude": r["longitude"],
            "karte": f"https://www.openstreetmap.org/?mlat={r['latitude']}&mlon={r['longitude']}#map=13/{r['latitude']}/{r['longitude']}"}


@mcp.tool()
async def search_caches(
    lat: float | None = None,
    lon: float | None = None,
    radius_m: int = 5000,
    ort: str | None = None,
    box: str | None = None,
    take: int = 100,
    skip: int = 0,
    sortierung: str = "distance",
    aufsteigend: bool | None = None,
    typen: list[str] | None = None,
    groessen: list[str] | None = None,
    schwierigkeit: str | None = None,
    terrain: str | None = None,
    min_favoriten: int | None = None,
    funde_ausblenden: bool = False,
    eigene_ausblenden: bool = False,
    name: str | None = None,
    attribute: list[str] | None = None,
    versteckt_von: str | None = None,
    gefunden_von: str | None = None,
    nicht_gefunden_von: str | None = None,
    gelegt_nach: str | None = None,
    gelegt_vor: str | None = None,
    premium: bool | None = None,
    deaktivierte: bool | None = None,
    archivierte_einbeziehen: bool = False,
    vergangene_events_ausblenden: bool = False,
    mit_eigener_notiz: bool = False,
    mit_korrigierten_koordinaten: bool = False,
    mit_attributen: bool = True,
) -> dict:
    """Sucht Geocaches mit allen Metadaten der Suche (Favoriten, D/T, Typ, Größe, Status, Attribute,
    Region, Legedatum, letzter Fund, Trackables, Entfernung). Bis zu 1000 Treffer pro Aufruf.

    Ort: entweder lat/lon (+ radius_m), oder ort (Name/Adresse, wird geokodiert), oder
    box="N,W,S,E" für ein Rechteck (z. B. "52.53,13.39,52.51,13.42").
    sortierung: "distance" oder "favoritepoint"; aufsteigend standardmäßig True bei distance, sonst False.
    typen: z. B. ["tradi", "multi", "mystery", "earthcache", "event", "wherigo"] oder IDs.
    groessen: z. B. ["micro", "small", "regular", "large", "other", "virtual"].
    schwierigkeit/terrain: "1-3" (Bereich in 0,5-Schritten) oder "1,2.5,4".
    attribute: Attribut-IDs oder Namen (z. B. ["dogs", "kids", "night", 24]); Cache muss alle haben.
    versteckt_von / gefunden_von / nicht_gefunden_von: Benutzernamen.
    gelegt_nach / gelegt_vor: Datum JJJJ-MM-TT.
    premium / deaktivierte: True = nur diese, False = ausblenden, None = egal.
    Blättern mit skip/take; "gesamt" nennt die Gesamtzahl der Treffer.
    """
    params: dict = {"skip": skip, "take": max(1, min(take, 1000)), "sort": sortierung}
    if aufsteigend is None:
        aufsteigend = sortierung == "distance"
    params["asc"] = "true" if aufsteigend else "false"
    params.update(_filter_params(
        typen=typen, groessen=groessen, schwierigkeit=schwierigkeit, terrain=terrain,
        min_favoriten=min_favoriten, funde_ausblenden=funde_ausblenden, eigene_ausblenden=eigene_ausblenden,
        name=name, attribute=attribute, versteckt_von=versteckt_von, gefunden_von=gefunden_von,
        nicht_gefunden_von=nicht_gefunden_von, gelegt_nach=gelegt_nach, gelegt_vor=gelegt_vor,
        premium=premium, deaktivierte=deaktivierte, archivierte_einbeziehen=archivierte_einbeziehen,
        vergangene_events_ausblenden=vergangene_events_ausblenden, mit_eigener_notiz=mit_eigener_notiz,
        mit_korrigierten_koordinaten=mit_korrigierten_koordinaten,
    ))
    if ort and lat is None:
        g = await ort_suchen(ort)
        if "latitude" not in g:
            return {"fehler": f"Ort '{ort}' nicht gefunden."}
        lat, lon = g["latitude"], g["longitude"]
    if box:
        params["box"] = box.replace(" ", "")
    elif lat is not None and lon is not None:
        params["origin"] = f"{lat},{lon}"
        params["rad"] = radius_m
    else:
        return {"fehler": "Bitte lat/lon, ort oder box angeben."}
    if box and lat is not None and lon is not None:
        params["origin"] = f"{lat},{lon}"  # nur für Entfernung/Sortierung
    data = await client().get("/api/proxy/web/search/v2", params)
    results = data.get("results", [])
    return {
        "gesamt": data.get("total"),
        "zentrum": f"{lat}, {lon}" if lat is not None else None,
        "box": box,
        "skip": skip,
        "anzahl": len(results),
        "weitere": (data.get("total") or 0) > skip + len(results),
        "caches": [_cache(r, attribute=mit_attributen) for r in results],
    }


@mcp.tool()
async def caches_bulk(codes: list[str], mit_beschreibung: bool = False, mit_logs: bool = False) -> dict:
    """Lädt die Listings vieler Caches auf einmal (20 pro Anfrage über tRPC), z. B. die Codes aus search_caches.
    Liefert je Cache: Metadaten, Hint, Kurzbeschreibung, eigener Fund-/DNF-/Favoritenstatus, Anzahl Logs.
    mit_beschreibung: auch die volle Listing-Beschreibung (als Text); mit_logs: die letzten 10 Logs. Max. 500 Codes.
    Achtung: geocaching.com begrenzt Listings stark (ausgeruht ca. 20-100, danach nur einige pro Minute).
    Nicht geladene Codes stehen in "fehlgeschlagen". Für reine Metadaten search_caches nutzen (bis 1000 je Aufruf).
    """
    codes = [c.strip().upper() for c in codes if c and c.strip()][:500]
    res = await client().trpc("web.geocache.preview", [{"referenceCode": c} for c in codes])
    out = []
    for code, d in zip(codes, res):
        if not d or "fehler" in d:
            out.append({"code": code, "fehler": (d or {}).get("fehler", "keine Daten")})
            continue
        item = _cache(d)
        item.update(_clean({
            "hint": d.get("hint"),
            "kurzbeschreibung": _strip_html(d.get("shortDescription")),
            "logs_gesamt": d.get("totalActivities"),
        }))
        if mit_beschreibung:
            item["beschreibung"] = _strip_html(d.get("description"))
        if mit_logs:
            item["letzte_logs"] = [_activity(a) for a in d.get("recentActivities") or []]
        out.append(item)
    failed = [c["code"] for c in out if "fehler" in c]
    result = {"anzahl": len(out), "caches": out}
    if failed:
        result["fehlgeschlagen"] = failed
        result["hinweis"] = ("Diese Codes konnten nicht geladen werden: geocaching.com liefert nach einigen Dutzend "
                             "Listings in kurzer Zeit nur noch leere Antworten. Später erneut mit caches_bulk abfragen. "
                             "Die Metadaten aus search_caches (Favoriten, D/T, Attribute …) sind davon nicht betroffen.")
    return result


@mcp.tool()
async def cache_preview(code: str) -> dict:
    """Listing eines Caches: Beschreibung (HTML), Hint, eigener Fundstatus und letzte 10 Logs."""
    d = await _preview(code.upper())
    out = _cache(d)
    out.update(_clean({
        "kurzbeschreibung": d.get("shortDescription"),
        "beschreibung": d.get("description"),
        "hint": d.get("hint"),
        "logs_gesamt": d.get("totalActivities"),
        "letzte_logs": [_activity(a) for a in d.get("recentActivities") or []],
    }))
    return out


@mcp.tool()
async def cache_details(code: str) -> dict:
    """Alle Metadaten eines Caches: Typ, D/T, Größe, Favoriten, Favoriten-Quote, Status, Attribute,
    Legedatum, Veröffentlichung, Log-Zahlen je Typ (Funde, DNFs, Wartung …), zusätzliche Wegpunkte,
    Trackable-Anzahl, eigener Status. Ohne Beschreibung und Logs (dafür cache_preview / cache_logs)."""
    code = code.upper()
    c = client()
    prev = await _preview(code)
    det = await c.get(f"/api/proxy/web/v1/geocache/{code}")
    page = await _cache_page(code)
    m = re.search(r"userToken\s*=\s*'([^']+)'", page)
    if m:
        c._log_tokens[code] = m.group(1)

    out = _cache(prev)
    counts = _log_counts(page)
    extra = await c.trpc("web.geocache.favoritePoints", [{"referenceCode": code}])
    quote = extra[0] if extra and isinstance(extra[0], (int, float)) else None
    coords = (await c.trpc("web.geocache.coordinates", [{"referenceCode": code}]))[0] or {}
    korr = {k: v for k, v in coords.items() if k not in ("postedCoordinates", "userFound", "fehler")} if isinstance(coords, dict) else {}
    out.update(_clean({
        "status": _cache(det).get("status") or out.get("status"),
        "veroeffentlicht": (det.get("publishDate") or "")[:10] or None,
        "trackables": det.get("trackableCount"),
        "attribute": _page_attributes(page),
        "logs_gesamt": prev.get("totalActivities"),
        "log_zahlen": counts,
        "favoriten_quote_prozent": quote,
        "eigene_koordinaten": korr or None,
        "von_mir_favorisiert": (det.get("callerSpecific") or {}).get("favorited"),
        "owner_code": (det.get("owner") or {}).get("referenceCode"),
        "id": det.get("id"),
        "wegpunkte": [_clean({
            "prefix": w.get("prefix"),
            "name": w.get("name"),
            "typ": w.get("waypointTypeName"),
            "koordinaten": _coords(w.get("coordinates")),
            "beschreibung": _strip_html(w.get("description")),
        }) for w in det.get("additionalWaypoints") or []],
    }))
    if quote is not None:
        out["hinweis_favoriten_quote"] = "Offizielle Quote von geocaching.com: Favoriten im Verhältnis zu Premium-Funden."
    return out


@mcp.tool()
async def cache_logs(code: str, seite: int = 1, anzahl: int = 25, mit_upvotes: bool = False) -> dict:
    """Logbuch eines Caches, seitenweise (neueste zuerst), max. 100 pro Seite.
    Je Log: Typ, Datum, Autor (mit Fundzahl), Text, ob ein Favoritenpunkt vergeben wurde, Bildanzahl.
    mit_upvotes: zusätzlich 'Great story'/'Hilfreich'-Stimmen je Log (eine Anfrage mehr)."""
    code = code.upper()
    c = client()
    if code not in c._log_tokens:
        page = await _cache_page(code)
        m = re.search(r"userToken\s*=\s*'([^']+)'", page)
        if not m:
            return {"fehler": "Logbuch-Token nicht gefunden (Cache unbekannt oder Premium-Cache?)."}
        c._log_tokens[code] = m.group(1)
    params = {"tkn": c._log_tokens[code], "idx": max(1, seite), "num": max(1, min(anzahl, 100)),
              "sp": "false", "sf": "false", "decrypt": "false"}
    d = await c.get_web("/seek/geocache.logbook", params)
    if d.get("status") != "success":
        c._log_tokens.pop(code, None)
        return {"fehler": d.get("msg") or "Logbuch nicht abrufbar."}
    logs = [_clean({
        "log_id": l.get("LogID"),
        "typ": l.get("LogType"),
        "datum": l.get("Visited"),
        "erstellt": l.get("Created"),
        "autor": l.get("UserName"),
        "autor_funde": l.get("GeocacheFindCount"),
        "favorit_vergeben": l.get("FavoritePointUsed"),
        "text": _strip_html(l.get("LogText")),
        "bilder": len(l.get("Images") or []) or None,
        "koordinaten": l.get("LatLonString") or None,
    }) for l in d.get("data", [])]
    if mit_upvotes and logs:
        ids = ",".join(str(l["log_id"]) for l in logs)
        up = await c.get("/api/proxy/web/v1/Geocaches/logs/upvote", {"geocacheLogIds": ids})
        for l in logs:
            u = up.get(str(l["log_id"])) or {}
            l["great_story"] = (u.get("greatStory") or {}).get("count")
            l["hilfreich"] = (u.get("helpful") or {}).get("count")
    p = d.get("pageInfo") or {}
    return {"code": code, "seite": p.get("idx"), "seiten": p.get("totalPages"), "logs_gesamt": p.get("totalRows"), "logs": logs}


@mcp.tool()
async def cache_trackables(code: str, take: int = 50) -> dict:
    """Trackables (Travelbugs, Coins), die gerade im Cache liegen."""
    d = await client().get(f"/api/proxy/web/v1/trackables/geocache/{code.upper()}", {"skip": 0, "take": min(take, 100)})
    return {"gesamt": d.get("total"), "trackables": [_trackable(t) for t in d.get("data", [])]}


@mcp.tool()
async def cache_in_listen(code: str, take: int = 20) -> dict:
    """Öffentliche Bookmarklisten, die diesen Cache enthalten, sowie die eigenen Listen mit diesem Cache."""
    c = client()
    pub = await c.get(f"/api/proxy/web/v1/geocache/{code.upper()}/bookmarklists", {"take": min(take, 100)})
    mine = await c.get(f"/api/proxy/web/v1/geocache/{code.upper()}/bookmarklists/mine")
    return {
        "gesamt": pub.get("total"),
        "listen": [_list(l) for l in pub.get("data", [])],
        "meine_listen": [_list(l) for l in mine] if isinstance(mine, list) else mine,
    }


def _list(l: dict) -> dict:
    return _clean({
        "code": l.get("referenceCode"),
        "name": l.get("name"),
        "beschreibung": l.get("description") or None,
        "caches": l.get("count"),
        "davon_gefunden": l.get("findCount"),
        "owner": (l.get("owner") or {}).get("username"),
        "oeffentlich": l.get("isPublic"),
        "geteilt": l.get("isShared"),
        "erstellt": (l.get("createdUtc") or "")[:10] or None,
        "geaendert": (l.get("lastUpdateUtc") or "")[:10] or None,
        "url": f"{BASE}/plan/lists/{l['referenceCode']}" if l.get("referenceCode") else None,
    })


def _trackable(t: dict) -> dict:
    return _clean({
        "code": t.get("referenceCode"),
        "name": t.get("name"),
        "typ_id": t.get("trackableType"),
        "owner": (t.get("owner") or {}).get("userName"),
        "besitzer_aktuell": (t.get("holder") or {}).get("userName"),
        "freigegeben": (t.get("dateReleased") or "")[:10] or None,
        "km_gereist": round(t["distanceTraveledInKilometers"], 1) if t.get("distanceTraveledInKilometers") else None,
        "vermisst": t.get("isMissing") or None,
        "aktiv": t.get("isActive"),
        "beschreibung": _strip_html(t.get("description")),
        "url": f"{BASE}/track/details.aspx?tracker={t['referenceCode']}" if t.get("referenceCode") else None,
    })


@mcp.tool()
async def meine_listen(take: int = 100) -> dict:
    """Eigene Bookmarklisten mit Anzahl Caches und gefundenen Caches."""
    d = await client().get("/api/proxy/web/v1/lists", {"type": "bm", "take": min(take, 100)})
    return {"gesamt": d.get("total"), "listen": [_list(l) for l in d.get("data", [])]}


@mcp.tool()
async def liste_caches(listen_code: str, take: int = 100, skip: int = 0) -> dict:
    """Caches einer Bookmarkliste (eigene oder öffentliche) mit Metadaten und eigenem Fundstatus."""
    code = listen_code.upper()
    c = client()
    info = await c.get(f"/api/proxy/web/v1/lists/{code}")
    d = await c.get(f"/api/proxy/web/v1/lists/{code}/geocaches", {"skip": skip, "take": min(take, 1000)})
    return {"liste": _list(info), "gesamt": d.get("total"), "caches": [_cache(r) for r in d.get("data", [])]}


@mcp.tool()
async def liste_gpx(listen_code: str) -> dict:
    """Speichert eine Bookmarkliste als GPX-Datei (mit Listings und Logs) im Download-Ordner."""
    code = listen_code.strip().upper()
    if not re.fullmatch(r"BM[A-Z0-9]+", code):
        return {"fehler": "Ungültiger Listen-Code (erwartet BM…)"}
    data = await client().get_web(f"/api/live/v1/gpx/list/{code}", kind="bytes")
    GPX_DIR.mkdir(parents=True, exist_ok=True)
    path = GPX_DIR / f"{code}.gpx"
    path.write_bytes(data)
    return {"datei": str(path), "bytes": len(data), "wegpunkte": data.count(b"<wpt ")}


@mcp.tool()
async def benutzer_profil(benutzer_code: str | None = None) -> dict:
    """Profil eines Geocachers nach Referenzcode (PR…); ohne Angabe das eigene Profil.
    Enthält Funde, Verstecke, Mitglied seit, Mitgliedschaft, Land/Region."""
    c = client()
    if not benutzer_code:
        benutzer_code = (await c.me()).get("referenceCode")
    u = await c.get(f"/api/proxy/web/v1/users/{benutzer_code.upper()}")
    return _clean({
        "code": u.get("referenceCode"),
        "name": u.get("username"),
        "funde": u.get("findCount"),
        "verstecke": u.get("hideCount"),
        "mitglied_seit": (u.get("dateCreated") or "")[:10] or None,
        "premium": u.get("isPremium"),
        "premium_bis": (u.get("membershipExpirationDate") or "")[:10] or None,
        "land": (u.get("location") or {}).get("country"),
        "region": (u.get("location") or {}).get("stateRegion"),
        "heimkoordinaten": _coords(u.get("homeCoordinate")),
        "freie_favoritenpunkte": u.get("availableFavoritePoints"),
        "profil": f"{BASE}/p/?guid={u['publicGuid']}" if u.get("publicGuid") else None,
    })


@mcp.tool()
async def mein_inventar() -> dict:
    """Trackables, die man gerade selbst bei sich trägt."""
    d = await client().get("/api/proxy/web/v1/trackables/inventory", {"take": 100})
    return {"gesamt": d.get("total"), "trackables": [_trackable(t) for t in d.get("data", [])]}


@mcp.tool()
async def trackable_details(code: str) -> dict:
    """Details eines Trackables (TB…): Name, Owner, aktueller Besitzer, gereiste km, Beschreibung."""
    return _trackable(await client().get(f"/api/proxy/web/v1/trackables/{code.upper()}"))


@mcp.tool()
async def events_in_der_naehe(
    lat: float | None = None, lon: float | None = None, radius_km: int = 100,
    von: str | None = None, bis: str | None = None, mit_freunden: bool = True,
) -> dict:
    """Events im Umkreis (Standard: Heimkoordinaten, 100 km, heute bis +60 Tage). Datumsformat JJJJ-MM-TT."""
    c = client()
    me = await c.me()
    if lat is None or lon is None:
        u = await c.get(f"/api/proxy/web/v1/users/{me['referenceCode']}")
        hc = u.get("homeCoordinate") or {}
        lat, lon = hc.get("latitude"), hc.get("longitude")
        if lat is None:
            return {"fehler": "Keine Heimkoordinaten hinterlegt, bitte lat/lon angeben."}
    von = von or date.today().isoformat()
    bis = bis or (date.today() + timedelta(days=60)).isoformat()
    d = await c.get(f"/api/proxy/web/v1/activities/account/{me['referenceCode']}/events", {
        "start": von, "end": bis, "latitude": lat, "longitude": lon,
        "includeFriendsActivity": "true" if mit_freunden else "false", "radiusInMiles": radius_km / 1.609344,
    })
    events = []
    for e in d.get("data", []):
        a = e.get("attributes") or {}
        known = {"name", "cacheTypeId", "distanceInMiles", "distanceInKm", "isAttended", "isRsvp",
                 "isArchived", "isAvailable", "dateTimeStart", "dateTimeEnd", "bearing"}
        events.append(_clean({
            "code": (e.get("links") or {}).get("self", "").rsplit("/", 1)[-1] or None,
            "name": a.get("name"),
            "typ": CACHE_TYPES.get(a.get("cacheTypeId"), a.get("cacheTypeId")),
            "beginn": a.get("dateTimeStart"),
            "ende": a.get("dateTimeEnd"),
            "distanz_km": round(a["distanceInKm"], 1) if a.get("distanceInKm") is not None else None,
            "richtung_grad": round((a.get("bearing") or {}).get("degrees") or 0) if isinstance(a.get("bearing"), dict) else None,
            "teilgenommen": a.get("isAttended"),
            "teilnahme_geplant": a.get("isRsvp"),
            "status": "archiviert" if a.get("isArchived") else ("aktiv" if a.get("isAvailable", True) else "deaktiviert"),
            **{k: v for k, v in a.items() if k not in known and not isinstance(v, (dict, list))},
            "url": (e.get("links") or {}).get("self"),
        }))
    return {"von": von, "bis": bis, "anzahl": len(events), "events": events}


@mcp.tool()
async def zuletzt_angesehen(take: int = 20, seit_tagen: int = 30) -> dict:
    """Zuletzt auf geocaching.com angesehene Caches."""
    c = client()
    me = await c.me()
    since = (date.today() - timedelta(days=seit_tagen)).isoformat()
    d = await c.get(f"/api/proxy/web/v1/activities/account/{me['referenceCode']}/recentlyviewed",
                    {"take": min(take, 100), "viewedSinceDateTimeUtc": since})
    out = []
    for item in d:
        x = item.get("data") or {}
        out.append(_clean({
            "code": x.get("geocacheReferenceCode"),
            "name": x.get("name"),
            "typ": CACHE_TYPES.get(x.get("cacheTypeId"), x.get("cacheTypeId")),
            "favoriten": x.get("favoritePoints"),
            "versteckt": (x.get("placedDate") or "")[:10] or None,
            "zuletzt_gefunden": (x.get("lastFoundDate") or "")[:10] or None,
            **{k: v for k, v in x.items() if k in ("difficulty", "terrain", "containerTypeId", "ownerUsername")},
        }))
    return {"anzahl": len(out), "caches": out}


# ---------------------------------------------------------------- weitere Lese-Tools

@mcp.tool()
async def caches_entlang_route(
    start: str, ziel: str, puffer_km: float = 0.5, modus: str = "Driving",
    take: int = 200, skip: int = 0, sortierung: str = "distance",
    typen: list[str] | None = None, groessen: list[str] | None = None,
    schwierigkeit: str | None = None, terrain: str | None = None, min_favoriten: int | None = None,
    funde_ausblenden: bool = True, eigene_ausblenden: bool = True, attribute: list[str] | None = None,
    premium: bool | None = None, deaktivierte: bool | None = False, mit_attributen: bool = False,
) -> dict:
    """Caches entlang einer Route von start nach ziel (Adressen, Orte oder "lat,lon").
    puffer_km: maximaler Abstand zur Route; modus: "Driving", "Walking" oder "Bicycling".
    Filter wie bei search_caches; standardmäßig ohne eigene Funde, eigene Caches und deaktivierte."""
    c = client()
    route = await c.mutate("web.routes.computeRoute", {"origin": start, "destination": ziel})
    routes = (route or {}).get("routes") or []
    if not routes:
        return {"fehler": "Keine Route gefunden."}
    poly = routes[0]["polyline"]["encodedPolyline"]
    params = {"skip": skip, "take": max(1, min(take, 1000)), "sort": sortierung,
              "asc": "true" if sortierung == "distance" else "false"}
    params.update(_filter_params(
        typen=typen, groessen=groessen, schwierigkeit=schwierigkeit, terrain=terrain,
        min_favoriten=min_favoriten, funde_ausblenden=funde_ausblenden,
        eigene_ausblenden=eigene_ausblenden, attribute=attribute, premium=premium, deaktivierte=deaktivierte,
    ))
    data = await c.mutate("web.search.route", {
        "searchParams": urllib.parse.urlencode(params), "encodedPolyline": poly,
        "bufferMiles": puffer_km / 1.609344, "travelMode": modus,
    })
    results = (data or {}).get("results", [])
    return {
        "route_km": round(routes[0].get("distanceMeters", 0) / 1000, 1),
        "gesamt": (data or {}).get("total"),
        "skip": skip, "anzahl": len(results),
        "weitere": ((data or {}).get("total") or 0) > skip + len(results),
        "caches": [_cache(r, attribute=mit_attributen) for r in results],
    }


@mcp.tool()
async def log_bilder(code: str, log_code: str) -> dict:
    """Bilder eines Logs (GL…) zu einem Cache."""
    d = (await client().trpc("web.geocache.logImages", [{"referenceCode": code.upper(), "logReferenceCode": log_code.upper()}]))[0] or {}
    return {"gesamt": d.get("total"), "bilder": d.get("data")}


@mcp.tool()
async def meine_entwuerfe(take: int = 50, skip: int = 0) -> dict:
    """Eigene Log-Entwürfe (Field Notes / Drafts) mit Cache, Logtyp, Datum und Text-Vorschau."""
    d = await client().get("/api/proxy/web/v1/LogDrafts", {"sortAsc": "false", "skip": skip, "take": min(take, 100)})
    out = []
    for x in d.get("data", []):
        g = x.get("geocache") or {}
        out.append(_clean({
            "entwurf": x.get("referenceCode"),
            "cache": g.get("referenceCode"),
            "cache_name": g.get("name"),
            "typ": LOG_TYPES.get(x.get("logTypeId"), x.get("logTypeId")),
            "datum": (x.get("dateLoggedGeocacheTime") or x.get("dateLoggedUtc") or "")[:16] or None,
            "text": x.get("notePreview") or None,
            "bilder": x.get("imageCount") or None,
            "url": f"{BASE}/live/geocache/{g.get('referenceCode')}/draft/{x.get('referenceCode')}/compose" if g.get("referenceCode") else None,
        }))
    return {"gesamt": d.get("total"), "entwuerfe": out}


LOG_TYPE_IDS = {
    "gefunden": 2, "found": 2, "found it": 2, "dnf": 3, "nicht gefunden": 3, "notiz": 4, "note": 4,
    "benötigt archivierung": 7, "needs archived": 7, "teilnahme geplant": 9, "will attend": 9,
    "teilgenommen": 10, "attended": 10, "webcam-foto": 11, "webcam photo": 11,
    "deaktivieren": 22, "disable": 22, "aktivieren": 23, "enable": 23,
    "benötigt wartung": 45, "needs maintenance": 45, "owner-wartung": 46, "owner maintenance": 46,
    "koordinaten aktualisieren": 47, "update coordinates": 47,
}
TB_LOG_TYPE_IDS = {
    "mitgenommen": 13, "retrieve": 13, "aus cache genommen": 13, "abgelegt": 14, "drop": 14, "dropped off": 14,
    "notiz": 4, "note": 4, "von jemandem übernommen": 19, "grab": 19, "grabbed": 19,
    "entdeckt": 48, "discover": 48, "discovered": 48, "besucht": 75, "visit": 75, "visited": 75,
}


def _log_type(v, table: dict) -> int:
    if isinstance(v, int) or str(v).isdigit():
        return int(v)
    key = str(v).strip().lower()
    if key not in table:
        raise ValueError(f"Unbekannter Logtyp '{v}'. Erlaubt: {', '.join(sorted(table))} oder numerische IDs.")
    return table[key]


def _log_date(datum: str | None) -> str:
    """JJJJ-MM-TT (oder leer = heute) -> ISO-Zeitpunkt 12:00 UTC, wie ihn die Web-App sendet."""
    d = date.fromisoformat(datum) if datum else date.today()
    return f"{d.isoformat()}T12:00:00.000Z"


def _html_text(fragment: str) -> str:
    return re.sub(r"\s+", " ", _strip_html(fragment) or "").strip()


@mcp.tool()
async def meine_logs(logtyp: str | None = None) -> dict:
    """Die neuesten eigenen Cache-Logs (ca. 20, neueste zuerst) mit Gesamtzahl.
    logtyp optional, z. B. "gefunden", "dnf", "notiz" (filtert wie /my/logs.aspx)."""
    params = {"s": 1}
    if logtyp:
        params["lt"] = _log_type(logtyp, LOG_TYPE_IDS)
    page = await client().get_web("/my/logs.aspx", params, kind="text", follow=True)
    total = re.search(r"Gesamtzahl:\s*<b>([\d.,]+)</b>|Total Records:\s*<b>([\d.,]+)</b>", page)
    i = page.find('<table class="Table">')
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page[i:] if i >= 0 else "", re.S):
        lt = re.search(r'/images/logtypes/(\d+)\.png"[^>]*title="([^"]*)"', tr)
        gc = re.search(r'/geocache/(GC\w+)">([^<]*)</a>', tr)
        if not (lt and gc):
            continue
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        log = re.search(r'href="([^"]*/live/log/(GL\w+))"', tr)
        rows.append(_clean({
            "typ": LOG_TYPES.get(int(lt.group(1)), htmllib.unescape(lt.group(2))),
            "datum": _html_text(tds[2]) if len(tds) > 2 else None,
            "cache": gc.group(1),
            "name": htmllib.unescape(gc.group(2)),
            "region": _html_text(tds[4]) if len(tds) > 4 else None,
            "log": log.group(2) if log else None,
        }))
    n = total and (total.group(1) or total.group(2))
    return {"gesamt": int(re.sub(r"[.,]", "", n)) if n else None, "anzahl": len(rows), "logs": rows,
            "hinweis": "Nur die neueste Seite. Für alle Funde mit Metadaten: search_caches(gefunden_von=<eigener Name>, box=...)."}


@mcp.tool()
async def meine_caches() -> dict:
    """Eigene versteckte Caches mit Favoriten, Typ, Region, Legedatum, letztem Fund und Trackables,
    dazu die Owner-Übersicht (Wartungsbedarf, deaktivierte, Reviewer-Notizen)."""
    c = client()
    page = await c.get_web("/my/owned.aspx", kind="text", follow=True)
    caches = []
    for seg in page.split('<tr class="UserOwned')[1:]:
        seg = seg.split("</tr>")[0]
        code = re.search(r"\|\s*(GC\w+)\s*\|\s*([^<]*)</span>", seg)
        if not code:
            continue
        dates = re.findall(r'<span class="small">\s*([^<]*?)\s*(?:<br\s*/>)?\s*</span>', seg)
        caches.append(_clean({
            "code": code.group(1),
            "name": htmllib.unescape((re.search(r'class="lnk[^"]*"><span>(.*?)</span>', seg) or [None, ""])[1]),
            "archiviert": bool(re.search(r'class="lnk[^"]*Strike[^"]*"><span>', seg)) or None,
            "typ": htmllib.unescape((re.search(r'WptTypes/\d+\.gif" alt="([^"]*)"', seg) or [None, ""])[1]) or None,
            "favoriten": int(re.search(r'class="favorite-rank">(\d+)<', seg).group(1)) if re.search(r'class="favorite-rank">(\d+)<', seg) else None,
            "region": htmllib.unescape(code.group(2)).strip() or None,
            "premium": "premium_only.png" in seg or None,
            "trackables": int(re.search(r'data-tbcount="(\d+)"', seg).group(1)) if re.search(r'data-tbcount="(\d+)"', seg) else None,
            "versteckt": dates[-2] if len(dates) >= 2 else None,
            "letzter_fund": dates[-1] if dates else None,
            "url": f"{BASE}/geocache/{code.group(1)}",
        }))
    counts = await c.get("/api/proxy/web/v1/cacheowner/geocaches/counts", {"properties": ",".join([
        "disabledPublishedCaches", "disabledPublishedEvents", "needsMaintenance", "publishedReviewerNoteCaches",
        "publishedReviewerNoteEvents", "publishedLowHealthCaches", "unpublishedReviewerNoteCaches",
        "unpublishedReviewerNoteEvents", "unpublishedCaches", "unpublishedEvents", "publishedCaches",
        "publishedEvents", "archivedCaches", "archivedEvents"])})
    return {"anzahl": len(caches), "caches": caches, "owner_uebersicht": counts}


@mcp.tool()
async def statistik(benutzer: str | None = None, max_zeichen: int = 15000) -> dict:
    """Statistikseite eines Geocachers als Text (Funde je Typ, D/T-Matrix, Fundserien, Länder,
    Meilensteine, Funde je Tag/Monat …). Ohne benutzer die eigene."""
    params = {"tab": "stats"}
    if benutzer:
        params["u"] = benutzer
    page = await client().get_web("/p/default.aspx", params, kind="text", follow=True)
    body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S)
    i = body.find("Statistiken von")
    if i < 0:
        i = body.find("Statistics for")
    j = body.find("Wirb mit uns")
    text = _html_text(body[i if i >= 0 else 0: j if j > 0 else None])
    return {"benutzer": benutzer or (await client().me()).get("username"), "zeichen": len(text),
            "text": text[:max_zeichen], "gekuerzt": len(text) > max_zeichen}


@mcp.tool()
async def souvenirs(benutzer: str | None = None) -> dict:
    """Souvenirs eines Geocachers mit Datum (ohne benutzer: die eigenen)."""
    params = {"tab": "souvenirs"}
    if benutzer:
        params["u"] = benutzer
    page = await client().get_web("/p/default.aspx", params, kind="text", follow=True)
    items = [{"name": htmllib.unescape(n), "erhalten": e[:10]}
             for e, n in re.findall(r'data-earned="([^"]*)"\s+data-name="([^"]*)"', page)]
    return {"anzahl": len(items), "souvenirs": items}


@mcp.tool()
async def pocket_queries() -> dict:
    """Eigene Pocket Queries mit Name, max. Caches, zuletzt erzeugt und Links."""
    page = await client().get_web("/pocket/default.aspx", kind="text", follow=True)
    out = []
    for seg in re.split(r'id="ctl00_ContentBody_PQListControl1_PQRepeater_ctl\d+_uxPreviewInList"', page)[1:]:
        m = re.search(r'\((\d+)\)\s*<a href="[^"]*gcquery\.aspx\?guid=([0-9a-f-]+)"[^>]*>([^<]*)</a>', seg)
        if not m:
            continue
        cells = [_html_text(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", seg.split("</tr>")[0], re.S)]
        last = next((x for x in reversed(cells) if re.search(r"\d\d/\d\d/\d{4}|Nie|Never", x)), None)
        out.append(_clean({
            "name": htmllib.unescape(m.group(3)), "max_caches": int(m.group(1)), "guid": m.group(2),
            "zuletzt_erzeugt": last,
            "bearbeiten": f"{BASE}/pocket/gcquery.aspx?guid={m.group(2)}",
            "vorschau": f"{BASE}/seek/nearest.aspx?pq={m.group(2)}",
        }))
    return {"anzahl": len(out), "pocket_queries": out}


@mcp.tool()
async def trackable_reise(code: str, seite: int = 1) -> dict:
    """Reisegeschichte eines Trackables (Logs mit Datum, Typ, Cache, Ort, Strecke), 10 pro Seite."""
    c = client()
    page = await c.get_web("/track/details.aspx", {"tracker": code.upper()}, kind="text", follow=True)
    if seite > 1:
        tid = re.search(r"details\.aspx\?id=(\d+)&(?:amp;)?page=", page)
        if not tid:
            return {"fehler": "Keine weiteren Seiten."}
        page = await c.get_web("/track/details.aspx", {"id": tid.group(1), "page": seite}, kind="text", follow=True)
    total = re.search(r"(\d+)-(\d+) of (\d+) records", page)
    logs = []
    for m in re.finditer(r'<tr class="Data BorderTop[^"]*">\s*<th[^>]*>\s*<img[^>]*title="([^"]*)"[^>]*/>\s*&nbsp;\s*([\d/]+)\s*</th>'
                         r'\s*<td>(.*?)</td>\s*<td>(.*?)</td>\s*<td[^>]*>\s*<a href="([^"]+)"', page, re.S):
        cache = re.search(r"/geocache/(GC\w+)", m.group(3))
        logs.append(_clean({
            "typ": htmllib.unescape(m.group(1)), "datum": m.group(2),
            "text": _html_text(m.group(3)), "cache": cache.group(1) if cache else None,
            "ort": _html_text(m.group(4)).replace("\xa0", " ") or None, "log": m.group(5),
        }))
    return {"code": code.upper(), "seite": seite, "logs_gesamt": int(total.group(3)) if total else None, "logs": logs}


@mcp.tool()
async def freunde(beginnt_mit: str = "") -> dict:
    """Eigene Freunde auf geocaching.com (optional nach Namensanfang gefiltert)."""
    d = (await client().trpc("web.account.friendAccounts", [{"startsWith": beginnt_mit, "filterPremium": False}]))[0] or []
    return {"anzahl": len(d) if isinstance(d, list) else 0,
            "freunde": [{"name": f.get("username"), "code": f.get("referenceCode")} for f in d] if isinstance(d, list) else d}


@mcp.tool()
async def ignore_liste(take: int = 500) -> dict:
    """Caches auf der eigenen Ignore-Liste."""
    c = client()
    lists = (await c.trpc("web.lists.get", [{"type": "il", "take": 1, "skip": 0}]))[0] or {}
    il = (lists.get("data") or [None])[0]
    if not il:
        return {"anzahl": 0, "caches": [], "hinweis": "Keine Ignore-Liste vorhanden."}
    d = await c.get(f"/api/proxy/web/v1/lists/{il['referenceCode']}/geocaches", {"skip": 0, "take": min(take, 1000)})
    return {"liste": il["referenceCode"], "gesamt": d.get("total"), "caches": [_cache(r) for r in d.get("data", [])]}


@mcp.tool()
async def geotours() -> dict:
    """Alle GeoTours (Name, Code, Beschreibung)."""
    d = await client().get_web("/play/geotours/home/getgeotours")
    return {"anzahl": len(d), "geotours": [_clean({
        "code": t.get("ReferenceCode"), "name": t.get("Name"),
        "beschreibung": (_strip_html(t.get("Description")) or "")[:300] or None,
        "url": f"{BASE}/play/geotours/{t.get('ReferenceCode')}" if t.get("ReferenceCode") else None,
    }) for t in d]}


# ---------------------------------------------------------------- Schreibende Tools (zweistufig)

def _confirm(aktion: str, details: dict, bestaetigung: str | None) -> dict | None:
    """Gibt eine Vorschau mit Code zurück, solange bestaetigung nicht genau zu diesen Details passt."""
    code = hashlib.sha256(json.dumps([aktion, details], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:6]
    if bestaetigung == code:
        return None
    return {
        "ausgefuehrt": False,
        "aktion": aktion,
        "details": details,
        "bestaetigungscode": code,
        "hinweis": ("Noch nichts passiert. Zeige dem Nutzer diese Vorschau und rufe das Tool erst nach seiner "
                    "ausdrücklichen Zustimmung mit denselben Werten und bestaetigung=\"" + code + "\" erneut auf."),
    }


@mcp.tool()
async def liste_erstellen(name: str, beschreibung: str = "", oeffentlich: bool = False, bestaetigung: str | None = None) -> dict:
    """Legt eine neue Bookmarkliste an (zweistufig, siehe bestaetigung)."""
    details = {"name": name, "beschreibung": beschreibung, "oeffentlich": oeffentlich}
    if (v := _confirm("Liste erstellen", details, bestaetigung)):
        return v
    c = client()
    res = await c.mutate("web.lists.create", {"name": name[:150], "type": {"code": "bm"}})
    ref = (res or {}).get("referenceCode")
    if ref and (beschreibung or oeffentlich):
        await c.mutate("web.lists.update", {"referenceCode": ref, "name": name[:150], "description": beschreibung,
                                            "isPublic": oeffentlich, "isShared": oeffentlich, "isNotify": False})
    return {"ausgefuehrt": True, "liste": ref, "url": f"{BASE}/plan/lists/{ref}" if ref else None}


@mcp.tool()
async def liste_bearbeiten(
    listen_code: str, name: str | None = None, beschreibung: str | None = None, oeffentlich: bool | None = None,
    geteilt: bool | None = None, benachrichtigen: bool | None = None, bestaetigung: str | None = None,
) -> dict:
    """Ändert Name, Beschreibung oder Sichtbarkeit einer eigenen Liste (zweistufig)."""
    c = client()
    cur = await c.get(f"/api/proxy/web/v1/lists/{listen_code.upper()}")
    payload = {
        "referenceCode": listen_code.upper(),
        "name": name if name is not None else cur.get("name", ""),
        "description": beschreibung if beschreibung is not None else (cur.get("description") or ""),
        "isPublic": oeffentlich if oeffentlich is not None else bool(cur.get("isPublic")),
        "isShared": geteilt if geteilt is not None else bool(cur.get("isShared")),
        "isNotify": benachrichtigen if benachrichtigen is not None else bool(cur.get("isNotify")),
    }
    if (v := _confirm("Liste bearbeiten", payload, bestaetigung)):
        return v
    await c.mutate("web.lists.update", payload)
    return {"ausgefuehrt": True, "liste": payload["referenceCode"]}


@mcp.tool()
async def liste_loeschen(listen_code: str, bestaetigung: str | None = None) -> dict:
    """Löscht eine eigene Bookmarkliste endgültig (zweistufig)."""
    c = client()
    info = _list(await c.get(f"/api/proxy/web/v1/lists/{listen_code.upper()}"))
    details = {"liste": listen_code.upper(), "name": info.get("name"), "caches": info.get("caches"),
               "achtung": "Endgültig, kann nicht rückgängig gemacht werden."}
    if (v := _confirm("Liste löschen", details, bestaetigung)):
        return v
    await c.mutate("web.lists.delete", {"referenceCode": listen_code.upper()})
    return {"ausgefuehrt": True, "geloescht": listen_code.upper()}


@mcp.tool()
async def liste_caches_hinzufuegen(listen_code: str, cache_codes: list[str], bestaetigung: str | None = None) -> dict:
    """Fügt Caches zu einer Liste hinzu (zweistufig). Für die Ignore-Liste den Code aus ignore_liste nutzen."""
    codes = [x.strip().upper() for x in cache_codes if x.strip()]
    details = {"liste": listen_code.upper(), "caches": codes}
    if (v := _confirm("Caches zur Liste hinzufügen", details, bestaetigung)):
        return v
    res = await client().mutate("web.lists.addGeocaches", {"referenceCode": listen_code.upper(),
                                                           "geocaches": [{"referenceCode": x} for x in codes]})
    return {"ausgefuehrt": True, "liste": listen_code.upper(), "antwort": res}


@mcp.tool()
async def liste_caches_entfernen(listen_code: str, cache_codes: list[str], bestaetigung: str | None = None) -> dict:
    """Entfernt Caches aus einer Liste (zweistufig)."""
    codes = [x.strip().upper() for x in cache_codes if x.strip()]
    details = {"liste": listen_code.upper(), "caches": codes}
    if (v := _confirm("Caches aus Liste entfernen", details, bestaetigung)):
        return v
    for i in range(0, len(codes), 500):
        await client().mutate("web.lists.bulkDeleteGeocaches", {"listReferenceCode": listen_code.upper(),
                                                                "referenceCodes": codes[i:i + 500]})
    return {"ausgefuehrt": True, "liste": listen_code.upper(), "entfernt": len(codes)}


@mcp.tool()
async def log_entwurf_erstellen(
    cache_code: str, logtyp: str = "gefunden", text: str = "", datum: str | None = None,
    favorit: bool = False, bestaetigung: str | None = None,
) -> dict:
    """Legt einen privaten Log-Entwurf (Field Note) an, der später auf der Webseite/App abgeschickt
    werden kann (zweistufig). logtyp: gefunden, dnf, notiz, benötigt wartung …; datum JJJJ-MM-TT."""
    payload = {"geocacheReferenceCode": cache_code.upper(), "logTypeId": _log_type(logtyp, LOG_TYPE_IDS),
               "note": text, "dateLoggedUtc": _log_date(datum), "useFavoritePoint": favorit}
    if (v := _confirm("Log-Entwurf erstellen", payload, bestaetigung)):
        return v
    res = await client().mutate("web.logs.createLogDraft", payload)
    return {"ausgefuehrt": True, "entwurf": res}


@mcp.tool()
async def log_entwurf_bearbeiten(
    entwurf_code: str, logtyp: str = "gefunden", text: str = "", datum: str | None = None,
    favorit: bool = False, bestaetigung: str | None = None,
) -> dict:
    """Überschreibt einen eigenen Log-Entwurf (LD…) mit neuem Typ, Text, Datum, Favorit (zweistufig)."""
    payload = {"referenceCode": entwurf_code.upper(), "logTypeId": _log_type(logtyp, LOG_TYPE_IDS),
               "note": text, "dateLoggedUtc": _log_date(datum), "useFavoritePoint": favorit}
    if (v := _confirm("Log-Entwurf bearbeiten", payload, bestaetigung)):
        return v
    res = await client().mutate("web.logs.updateLogDraft", payload)
    return {"ausgefuehrt": True, "entwurf": res}


@mcp.tool()
async def cache_loggen(
    cache_code: str, logtyp: str, text: str, datum: str | None = None, favorit: bool = False,
    trackables: list[dict] | None = None, entwurf_code: str | None = None, bestaetigung: str | None = None,
) -> dict:
    """Veröffentlicht einen Log auf geocaching.com (öffentlich sichtbar!, zweistufig).
    logtyp: gefunden, dnf, notiz, benötigt wartung, teilgenommen …; datum JJJJ-MM-TT (Standard heute).
    favorit: Favoritenpunkt vergeben. trackables: [{"code": "TB…", "aktion": "besucht"|"abgelegt"}].
    entwurf_code: einen vorhandenen Entwurf (LD…) damit abschicken."""
    body = {
        "logType": _log_type(logtyp, LOG_TYPE_IDS), "logDate": _log_date(datum), "logText": text,
        "images": [], "usedFavoritePoint": favorit,
    }
    if trackables:
        body["trackables"] = [{"trackableCode": t["code"].upper(),
                               "trackableLogTypeId": _log_type(t.get("aktion", "besucht"), TB_LOG_TYPE_IDS)}
                              for t in trackables]
    if entwurf_code:
        body["logDraftReferenceCode"] = entwurf_code.upper()
        body["geocacheReferenceCode"] = cache_code.upper()
    details = {"cache": cache_code.upper(), **body, "achtung": "Log wird sofort öffentlich unter deinem Namen veröffentlicht."}
    if (v := _confirm("Cache loggen", details, bestaetigung)):
        return v
    res = await client().mutate("web.logs.createGeocacheLog", {"referenceCode": cache_code.upper(), "body": body})
    log = (res or {}).get("logReferenceCode") if isinstance(res, dict) else None
    return {"ausgefuehrt": True, "log": log, "url": f"{BASE}/live/log/{log}" if log else None, "antwort": res}


@mcp.tool()
async def trackable_loggen(
    trackable_code: str, logtyp: str, text: str = "", datum: str | None = None,
    tracking_code: str | None = None, cache_code: str | None = None, bestaetigung: str | None = None,
) -> dict:
    """Loggt ein Trackable (öffentlich, zweistufig). logtyp: entdeckt, mitgenommen, abgelegt, notiz,
    besucht, von jemandem übernommen. tracking_code: der Code auf dem Trackable (für entdeckt/übernommen),
    cache_code: Cache für abgelegt/mitgenommen/besucht."""
    body = {"logType": _log_type(logtyp, TB_LOG_TYPE_IDS), "logDate": _log_date(datum), "logText": text,
            "images": [], "usedFavoritePoint": False}
    if tracking_code:
        body["trackingCode"] = tracking_code
    if cache_code:
        body["geocacheReferenceCode"] = cache_code.upper()
    details = {"trackable": trackable_code.upper(), **body, "achtung": "Log wird sofort öffentlich veröffentlicht."}
    if (v := _confirm("Trackable loggen", details, bestaetigung)):
        return v
    res = await client().mutate("web.logs.createTrackableLog", {"referenceCode": trackable_code.upper(), "body": body})
    return {"ausgefuehrt": True, "antwort": res}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        print("Angemeldet als", asyncio.run(interactive_login()))
    else:
        mcp.run()
