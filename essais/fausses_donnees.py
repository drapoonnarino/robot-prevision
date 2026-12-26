"""Fausses sources de données (Yahoo Finance, Nasdaq, FRED, CBOE), aux formats relevés sur les vraies le 26/12/2026."""
import json
import math
import random
import re
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse


class Sources:
    def __init__(self):
        self.remettre()

    def remettre(self):
        self.en_panne, self.lectures, self.casse = set(), [], set()


SOURCES = Sources()


def jours(n):
    j, sortie = date.today() - timedelta(days=1), []
    while len(sortie) < n:
        if j.weekday() < 5:
            sortie.append(j)
        j -= timedelta(days=1)
    return sortie[::-1]


def marche(code, n=1500, vol=0.015, depart=100.0):
    """Une série au hasard, toujours la même pour un même code."""
    r, v, s = random.Random(code), depart, []
    for j in jours(n):
        v *= math.exp(r.gauss(0, vol))
        s.append((j, v, v * (1 + abs(r.gauss(0, vol / 2))), v * (1 - abs(r.gauss(0, vol / 2)))))
    return s


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def rep(self, code, texte):
        b = texte.encode()
        self.send_response(code)
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        source = u.path.split("/")[1]
        chemin, p = u.path.removeprefix(f"/{source}"), parse_qs(u.query)
        SOURCES.lectures.append((source, chemin))
        assert "python" not in self.headers.get("User-Agent", "").lower() and "robot-prevision" in self.headers["User-Agent"]
        if source in SOURCES.en_panne:
            return self.rep(429, "Too Many Requests")
        if source in SOURCES.casse:
            return self.rep(200, "<html>page inattendue</html>")
        if source == "yahoo" and (m := re.fullmatch(r"/v8/finance/chart/(.+)", chemin)):
            code = unquote(m[1])
            s = marche(code)
            # Yahoo date chaque jour à minuit, heure de New York : 4 h UTC en été, 5 h en hiver, avec un seul décalage annoncé
            t = [int(datetime(j.year, j.month, j.day, 4 if 3 < j.month < 11 else 5, tzinfo=timezone.utc).timestamp()) for j, *_ in s]
            clot = [round(x[1], 4) for x in s]
            clot[5] = None
            return self.rep(200, json.dumps({"chart": {"result": [{"meta": {"symbol": code, "gmtoffset": -18000}, "timestamp": t, "indicators": {"quote": [
                {"close": clot, "high": [round(x[2], 4) for x in s], "low": [round(x[3], 4) for x in s], "open": clot, "volume": [1] * len(s)}]}}], "error": None}}))
        if source == "nasdaq" and (m := re.fullmatch(r"/api/quote/(\w+)/historical", chemin)):
            lignes = [{"date": f"{j:%m/%d/%Y}", "close": f"${c:,.2f}", "volume": "116,821,500", "open": f"${c:,.2f}", "high": f"${h:,.4f}", "low": f"${b:,.4f}"} for j, c, h, b in reversed(marche(m[1]))]
            return self.rep(200, json.dumps({"data": {"symbol": m[1], "totalRecords": len(lignes), "tradesTable": {"asOf": None, "rows": lignes}}, "message": None}))
        if source == "fred" and chemin == "/graph/fredgraph.csv":
            code = p["id"][0]
            if code == "INCONNUE":
                return self.rep(404, "<html>Not found</html>")
            if code == "MENSUELLE":
                lignes = [f"{a}-{m:02d}-01,{100 + (a - 2015) * 3 + m / 4}" for a in range(2015, 2027) for m in range(1, 13) if date(a, m, 1) < date.today() - timedelta(days=40)]
            else:
                lignes = [f"{j},{'.' if i % 97 == 5 else round(c, 2)}" for i, (j, c, _, _) in enumerate(marche(code, 700, 0.01, 4.0))]
            return self.rep(200, f"observation_date,{code}\n" + "\n".join(lignes) + "\n")
        if source == "cboe" and chemin == "/api/global/us_indices/daily_prices/VIX_History.csv":
            return self.rep(200, "DATE,OPEN,HIGH,LOW,CLOSE\r\n" + "\r\n".join(f"{j:%m/%d/%Y},{c:.6f},{h:.6f},{b:.6f},{c:.6f}" for j, c, h, b in marche("VIX", 2000, 0.05, 18.0)) + "\r\n")
        self.rep(404, "absent")


def demarrer():
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_port}"
    return {f"DONNEES_{n.upper()}": f"{base}/{n}" for n in ("yahoo", "nasdaq", "fred", "cboe")}
