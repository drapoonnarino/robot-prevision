"""Données chiffrées lues directement à la source que la question cite.

Quand les critères renvoient à Yahoo Finance, à FRED ou à l'indice VIX du CBOE, le robot lit la série lui-même et
mesure de combien elle bouge d'habitude sur la même durée. Claude reçoit le résultat sous forme de tableau. Ce calcul
ne touche pas au forfait. Si une source ne répond pas, la question est traitée sans tableau.

La méthode a été choisie sur 10 à 36 ans de vraies données, en n'utilisant à chaque date que le passé :
  - toutes les fenêtres passées de même longueur, ramenées à l'agitation du moment ;
  - agitation attendue = 80 % de l'agitation récente (facteur 0,97 par jour) + 20 % de l'agitation habituelle ;
  - aucune tendance supposée sur les séries de marché, et des extrêmes un peu élargis ;
  - pour une action, des tableaux séparés avec et sans publication de résultats pendant la période : mesuré sur
    2018-2025 (Nvidia, Microsoft, Tesla), le jour d'une publication pèse autant que 12 jours ordinaires de cette action.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

from .consignes import CENTILES
from .metaculus import Question

YAHOO = os.environ.get("DONNEES_YAHOO", "https://query1.finance.yahoo.com").rstrip("/")
NASDAQ = os.environ.get("DONNEES_NASDAQ", "https://api.nasdaq.com").rstrip("/")
FRED = os.environ.get("DONNEES_FRED", "https://fred.stlouisfed.org").rstrip("/")
CBOE = os.environ.get("DONNEES_CBOE", "https://cdn.cboe.com").rstrip("/")
AGENT = "Mozilla/5.0 (compatible; robot-prevision/1.1)"

# Série FRED la plus proche quand Yahoo ne répond pas : elle sert à mesurer l'agitation, jamais le niveau.
PROCHES = {"ES=F": "SP500", "^GSPC": "SP500", "SPY": "SP500", "NQ=F": "NASDAQ100", "^NDX": "NASDAQ100", "QQQ": "NASDAQ100", "^IXIC": "NASDAQCOM",
           "YM=F": "DJIA", "^DJI": "DJIA", "CL=F": "DCOILWTICO", "BZ=F": "DCOILBRENTEU", "NG=F": "DHHNGSP", "^TNX": "DGS10", "^VIX": "VIXCLS",
           "BTC-USD": "CBBTCUSD", "ETH-USD": "CBETHUSD"}
# Volatilité implicite par les options (FRED) : ce que le marché attend pour la suite.
IMPLICITES = {"ES=F": "VIXCLS", "^GSPC": "VIXCLS", "NQ=F": "VXNCLS", "^NDX": "VXNCLS", "CL=F": "OVXCLS", "GC=F": "GVZCLS"}
FONDS = set("SPY QQQ DIA IWM VOO VTI IVV GLD IAU SLV USO UNG TLT IEF HYG LQD XLE XLF XLK XLV EEM EFA ARKK SMH SOXX IBIT ETHA".split())  # ni résultats trimestriels, ni surprise
# Séries FRED en pourcentage (taux, écarts de taux, chômage) : elles bougent en points, pas en proportion.
EN_POINTS = re.compile(r"FRED (DGS|DFII|DFF|T\d|SOFR|FEDFUNDS|BAML|MORTGAGE|UNRATE|D?AAA|D?BAA)")


class DonneesIndisponibles(RuntimeError):
    pass


class SourceMuette(DonneesIndisponibles):
    """Le serveur ne répond pas du tout : on ne l'attend pas une deuxième fois pendant ce passage."""


@dataclass
class Serie:
    nom: str
    dates: list[date]
    clotures: list[float]
    hauts: list[float]
    bas: list[float]
    proche_de: str = ""  # rempli quand la vraie série n'a pas répondu et que celle-ci la remplace


@dataclass
class Fiche:
    texte: str
    tables: dict[str, dict[float, float]] = field(default_factory=dict)  # répartitions de la grandeur demandée, dans l'unité de la source


# --- lecture ---------------------------------------------------------------
def _lire(adresse: str) -> str:
    erreur = ""
    for essai in range(2):
        try:
            demande = urllib.request.Request(adresse, headers={"User-Agent": AGENT, "Accept": "*/*"})
            with urllib.request.urlopen(demande, timeout=15) as reponse:
                return reponse.read(12_000_000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            erreur = f"code {e.code}"
            if e.code not in (429, 500, 502, 503, 504):
                break
        except OSError:
            raise SourceMuette("pas de réponse") from None
        if essai == 0:
            time.sleep(float(os.environ.get("DONNEES_PAUSE", "3")))
    raise DonneesIndisponibles(erreur)


def _serie(nom: str, lignes: list[tuple[date, float, float, float]]) -> Serie:
    par_jour = {j: (c, h, b) for j, c, h, b in lignes if all(math.isfinite(v) for v in (c, h, b))}
    if len(par_jour) < 30:
        raise DonneesIndisponibles("historique trop court")
    jours = sorted(par_jour)
    return Serie(nom, jours, *([par_jour[j][k] for j in jours] for k in range(3)))


def _yahoo(code: str) -> Serie:
    recu = json.loads(_lire(f"{YAHOO}/v8/finance/chart/{urllib.parse.quote(code, safe='')}?range=10y&interval=1d"))["chart"]["result"][0]
    if str(recu["meta"].get("symbol", "")).upper() != code:
        raise DonneesIndisponibles("autre titre que celui demandé")
    decalage = (recu["meta"].get("gmtoffset") or 0) + 7200  # 2 h de marge : le décalage horaire d'été change d'une heure
    q = recu["indicators"]["quote"][0]
    lignes = [(datetime.fromtimestamp(t + decalage, timezone.utc).date(), c, h if h is not None else c, b if b is not None else c)
              for t, c, h, b in zip(recu["timestamp"], q["close"], q["high"], q["low"]) if c is not None]
    return _serie(f"Yahoo Finance {code}", lignes)


def _nasdaq(code: str) -> Serie:
    aujourdhui = date.today()
    recu = json.loads(_lire(f"{NASDAQ}/api/quote/{code}/historical?assetclass=stocks&fromdate={aujourdhui - timedelta(days=3650)}&limit=9999&todate={aujourdhui}"))
    prix = lambda v: float(str(v).replace("$", "").replace(",", ""))
    lignes = [(datetime.strptime(r["date"], "%m/%d/%Y").date(), prix(r["close"]), prix(r["high"]), prix(r["low"])) for r in recu["data"]["tradesTable"]["rows"]]
    return _serie(f"Nasdaq {code}", lignes)


def _fred(code: str) -> Serie:
    texte = _lire(f"{FRED}/graph/fredgraph.csv?id={code}&cosd={date.today().year - 12}-01-01")
    lignes = texte.strip().splitlines()
    if not lignes or not re.fullmatch(r"(observation_date|DATE),\w+", lignes[0].strip()):
        raise DonneesIndisponibles("série inconnue")
    valeurs = []
    for ligne in lignes[1:]:
        jour, _, v = ligne.strip().partition(",")
        if v not in ("", "."):
            valeurs.append((date.fromisoformat(jour), float(v), float(v), float(v)))
    return _serie(f"FRED {code}", valeurs)


def _cboe(code: str) -> Serie:
    lignes = _lire(f"{CBOE}/api/global/us_indices/daily_prices/{code}_History.csv").strip().splitlines()
    if not lignes[0].upper().startswith("DATE,OPEN,HIGH,LOW,CLOSE"):
        raise DonneesIndisponibles("fichier inattendu")
    valeurs = []
    for ligne in lignes[1:]:
        jour, _, haut, bas, cloture = ligne.split(",")[:5]
        valeurs.append((datetime.strptime(jour, "%m/%d/%Y").date(), float(cloture), float(haut), float(bas)))
    return _serie(f"CBOE {code}", valeurs)


LECTEURS = {"yahoo": _yahoo, "fred": _fred, "cboe": _cboe, "nasdaq": _nasdaq}
_memoire: dict[tuple[str, str], Serie | DonneesIndisponibles] = {}
_muettes: set[str] = set()
_verrou = threading.Lock()


def _charger(source: str, code: str) -> Serie:
    with _verrou:  # une seule lecture par série et par passage, même quand huit questions citent la même
        if (source, code) not in _memoire:
            try:
                if source in _muettes:
                    raise SourceMuette("pas de réponse")
                _memoire[source, code] = LECTEURS[source](code)
            except DonneesIndisponibles as e:
                if isinstance(e, SourceMuette):
                    _muettes.add(source)
                _memoire[source, code] = e
            except (ValueError, KeyError, TypeError, IndexError) as e:
                _memoire[source, code] = DonneesIndisponibles(f"réponse illisible ({type(e).__name__})")
        recu = _memoire[source, code]
    if isinstance(recu, DonneesIndisponibles):
        raise recu
    return recu


def charger(source: str, code: str) -> Serie:
    """La série citée, ou à défaut une autre source du même titre, ou à défaut une série très proche."""
    try:
        return _charger(source, code)
    except DonneesIndisponibles as premiere:
        if source == "yahoo" and re.fullmatch(r"[A-Z]{1,5}", code) and code not in PROCHES:
            return _charger("nasdaq", code)
        proche = PROCHES.get(code) if source == "yahoo" else "VIXCLS" if (source, code) == ("cboe", "VIX") else None
        if not proche:
            raise premiere
        s = _charger("fred", proche)
        return Serie(s.nom, s.dates, s.clotures, s.hauts, s.bas, proche_de=code)


# --- ce que la question cite -----------------------------------------------
def series_citees(q: Question) -> list[tuple[str, str]]:
    texte = f"{q.criteres}\n{q.details}"
    trouvees = []
    for m in re.finditer(r"finance\.yahoo\.com/quote/([^/?#\s)\]\"'<>]+)|fred\.stlouisfed\.org/(?:series/|graph/\?(?:[^\s)]*&)?id=)(\w+)|cboe\.com", texte):
        if m[1]:
            code = urllib.parse.unquote(m[1]).upper()
            s = ("yahoo", code) if re.fullmatch(r"\^?[A-Z0-9][A-Z0-9.=\-]{0,14}", code) else None
        elif m[2]:
            s = ("fred", m[2].upper())
        else:
            s = ("cboe", "VIX") if re.search(r"\bVIX\b", q.titre + texte) else None
        if s and s not in trouvees:
            trouvees.append(s)
    if ("cboe", "VIX") in trouvees and ("yahoo", "^VIX") in trouvees:
        trouvees.remove(("yahoo", "^VIX"))
    return trouvees


_MOIS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_M = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_PERIODE = re.compile(rf"\b{_M} (\d{{1,2}})(?:, ?(20\d\d))?\s*(?:-|–|—|to|through|and)\s*(?:{_M} )?(\d{{1,2}})\b(?:, ?(20\d\d))?", re.I)


def periode(q: Question) -> tuple[date | None, date | None]:
    """« Dec 21 - Jan 1 » dans le titre -> (21 décembre, 1er janvier). Sans période écrite : (None, date de résolution)."""
    repere = (q.resolution_prevue or q.fermeture)
    if repere is None:
        return None, None
    repere = repere.date()
    m = _PERIODE.search(q.titre)
    if m:
        try:
            mois_fin = _MOIS[(m[4] or m[1])[:3].lower()]
            annees = [int(m[6])] if m[6] else [repere.year - 1, repere.year, repere.year + 1]
            fin = min((date(a, mois_fin, int(m[5])) for a in annees), key=lambda d: abs((d - repere).days))
            mois_debut = _MOIS[m[1][:3].lower()]
            debut = date(int(m[3]) if m[3] else fin.year - (mois_debut > mois_fin), mois_debut, int(m[2]))
            if timedelta(0) < fin - debut < timedelta(days=370) and abs((fin - repere).days) < 75:
                return debut, fin
        except ValueError:
            pass
    return None, repere


# --- statistiques ----------------------------------------------------------
def jours_ouvres(apres: date, jusqua: date) -> int:
    """Nombre de jours de semaine après la première date, dernière comprise."""
    return sum(1 for i in range(1, (jusqua - apres).days + 1) if (apres + timedelta(days=i)).weekday() < 5)


def agitation(mouvements: list[float]) -> list[float]:
    """Taille attendue d'un mouvement d'un pas, à chaque date, d'après le passé seulement."""
    debut = mouvements[:60]
    recente, cumul, sortie = sum(m * m for m in debut) / len(debut), 0.0, []
    for i, m in enumerate(mouvements, 1):
        recente = 0.97 * recente + 0.03 * m * m
        cumul += m * m
        sortie.append(math.sqrt(max(0.8 * recente + 0.2 * cumul / i, 1e-18)))
    return sortie


def centiles(valeurs: list[float], poids: list[float] | None = None, elargi: float = 0.10) -> dict[float, float]:
    """Centiles d'un échantillon. elargi : part de l'échantillon étalée deux fois plus loin du milieu."""
    paires = sorted(zip(valeurs, poids or [1.0] * len(valeurs)))
    total, cumul, xs, ps = sum(p for _, p in paires), 0.0, [], []
    for x, p in paires:
        xs.append(x)
        ps.append((cumul + p / 2) / total)
        cumul += p

    def part(x: float) -> float:
        if x <= xs[0]:
            return 0.0
        if x >= xs[-1]:
            return 1.0
        i = bisect_left(xs, x)
        return ps[i] if xs[i] == xs[i - 1] else ps[i - 1] + (ps[i] - ps[i - 1]) * (x - xs[i - 1]) / (xs[i] - xs[i - 1])

    def inverse(cible: float, f, bas: float, haut: float) -> float:
        for _ in range(60):
            m = (bas + haut) / 2
            bas, haut = (m, haut) if f(m) < cible else (bas, m)
        return (bas + haut) / 2

    milieu = inverse(0.5, part, xs[0], xs[-1])
    f = lambda x: (1 - elargi) * part(x) + elargi * part(milieu + (x - milieu) / 2)
    return {c: inverse(c / 100, f, milieu + 2 * (xs[0] - milieu), milieu + 2 * (xs[-1] - milieu)) for c in CENTILES}


def _mediane(v: list[float]) -> float:
    return sorted(v)[len(v) // 2]


@dataclass
class _Fenetre:
    attente: int     # jours de bourse avant le début de la période
    duree: int       # jours de bourse encore à venir dans la période
    entamee: int     # position de la dernière clôture avant le début, si la période a commencé (sinon -1)


def _fenetre(dates: list[date], debut: date | None, fin: date, compter) -> _Fenetre:
    dernier = dates[-1]
    if debut is None:
        return _Fenetre(0, compter(dernier, fin), -1)
    if debut > dernier:
        attente = compter(dernier, debut - timedelta(days=1))
        return _Fenetre(attente, compter(dernier, fin) - attente, -1)
    return _Fenetre(0, compter(dernier, fin), max(0, bisect_left(dates, debut) - 1))


def _par_fenetres(mouvements: list[float], mesures: list[float], longueur: int, centrer: bool) -> tuple[list[float], float]:
    """Mesures passées rapportées à l'agitation de leur époque, et l'échelle à appliquer aujourd'hui."""
    s = agitation(mouvements)
    racine = math.sqrt(longueur)
    z = [m / (s[i] * racine) for i, m in enumerate(mesures) if i >= min(60, len(mesures) // 4)]
    if centrer:
        milieu = _mediane(z)
        z = [v - milieu for v in z]
    return z, s[-1] * racine


def ecart_de_rendements(a: Serie, b: Serie | None, debut: date | None, fin: date) -> tuple[_Fenetre, float, dict | None, str, tuple[float, float]]:
    """Rendement de a (moins celui de b), en points de pourcentage, sur la période.

    Renvoie la fenêtre, ce qui est déjà acquis, les centiles, une précision, et le poids de chaque titre dans l'agitation de l'écart."""
    jours = sorted(set(a.dates) & set(b.dates)) if b else a.dates
    if len(jours) < 120:
        raise DonneesIndisponibles("trop peu de jours en commun")
    ia = dict(zip(a.dates, a.clotures))
    ib = dict(zip(b.dates, b.clotures)) if b else {}
    pa, pb = [ia[j] for j in jours], [ib[j] for j in jours] if b else [1.0] * len(jours)
    if min(pa) <= 0 or min(pb) <= 0:  # le pétrole a coté moins de zéro le 20 avril 2020 : on garde ce qui suit
        k = max(i for i, (x, y) in enumerate(zip(pa, pb)) if x <= 0 or y <= 0) + 2
        jours, pa, pb = jours[k:], pa[k:], pb[k:]
        if len(jours) < 120:
            raise DonneesIndisponibles("trop peu de jours exploitables")
    f = _fenetre(jours, debut, fin, _compteur(jours))
    mult_a, mult_b = (pa[-1] / pa[f.entamee], pb[-1] / pb[f.entamee]) if f.entamee >= 0 else (1.0, 1.0)
    acquis = 100 * (mult_a - mult_b)
    if f.duree <= 0:
        return f, acquis, None, "", (1.0, 1.0)
    n, g = f.duree, f.attente
    ra, rb = ([100 * (p[i] / p[i - 1] - 1) for i in range(1, len(jours))] for p in (pa, pb))
    mouvements = [0.0] + [x - y for x, y in zip(ra, rb)]
    carre = lambda v: sum(m * m for m in v)
    mesures = [100 * (pa[i + g + n] / pa[i + g] - pb[i + g + n] / pb[i + g]) for i in range(len(jours) - g - n)]
    if len(mesures) < 100:
        raise DonneesIndisponibles("historique trop court pour cette durée")
    z, echelle = _par_fenetres(mouvements, mesures, n, True)
    poids_acquis = (mult_a + mult_b) / 2
    return f, acquis, {c: acquis + poids_acquis * echelle * v for c, v in centiles(z).items()}, \
        f"{len(z):,} past windows since {jours[0]}; daily volatility of this quantity: {echelle / math.sqrt(n):.2f} points now, {math.sqrt(carre(mouvements) / len(mouvements)):.2f} on average", \
        (carre(ra) / carre(mouvements), carre(rb) / carre(mouvements))


def _pas_typique(dates: list[date]) -> int:
    return _mediane([(y - x).days for x, y in zip(dates[-60:], dates[-59:])])


def _compteur(dates: list[date]):
    """Comment compter les pas à venir : jours de semaine, tous les jours (cryptomonnaies), semaines, mois..."""
    if _pas_typique(dates) > 4:
        moyen = (dates[-1] - dates[-60:][0]).days / (len(dates[-60:]) - 1)
        return lambda apres, jusqua: max(0, round((jusqua - apres).days / moyen))
    if sum(1 for d in dates[-60:] if d.weekday() >= 5) > 8:
        return lambda apres, jusqua: max(0, (jusqua - apres).days)
    return jours_ouvres


def niveau(s: Serie, debut: date | None, fin: date, extreme: str = "") -> tuple[_Fenetre, dict | None, str]:
    """Valeur en fin de période, ou plus haut / plus bas pendant la période (extreme = "max" ou "min")."""
    x = s.clotures
    relatif = min(x) > 0 and not EN_POINTS.match(s.nom)
    compter = _compteur(s.dates)
    journalier = _pas_typique(s.dates) <= 4
    f = _fenetre(s.dates, debut, fin, compter)
    n, g = f.duree, f.attente
    if n <= 0:
        return f, None, ""
    t = [math.log(v) for v in x] if relatif else x
    mouvements = [0.0] + [t[i] - t[i - 1] for i in range(1, len(t))]
    retour = (lambda v: math.exp(t[-1] + v)) if relatif else (lambda v: x[-1] + v)
    if not extreme:
        longueur = g + n
        mesures = [t[i + longueur] - t[i] for i in range(len(t) - longueur)]
        if len(mesures) < 40:
            raise DonneesIndisponibles("historique trop court pour cette durée")
        z, echelle = _par_fenetres(mouvements, mesures, longueur, journalier)
        res = {c: retour(echelle * v) for c, v in centiles(z).items()}
    else:
        longueur, choisir, source = g + n, (max if extreme == "max" else min), (s.hauts if extreme == "max" else s.bas)
        mesures = []
        for i in range(len(t) - longueur):
            v = choisir(source[i + g + 1:i + longueur + 1])
            mesures.append((math.log(v) if relatif else v) - t[i])
        if len(mesures) < 100:
            raise DonneesIndisponibles("historique trop court pour cette durée")
        z, echelle = _par_fenetres(mouvements, mesures, longueur, False)
        poids = None
        if "VIX" in s.nom:  # le VIX revient vers son niveau habituel : les périodes parties du même niveau comptent plus
            poids = [math.exp(-0.5 * ((v - t[-1]) / 0.4) ** 2) for v in t[len(mesures) - len(z):len(mesures)]]
        res = {c: retour(echelle * v) for c, v in centiles(z, poids, 0.0).items()}
        if f.entamee >= 0:
            deja = choisir(source[f.entamee + 1:])
            res = {c: choisir(v, deja) for c, v in res.items()}
    unite = f"{100 * echelle / math.sqrt(longueur):.2f}%" if relatif else f"{echelle / math.sqrt(longueur):.4g}"
    return f, res, f"{len(z):,} past windows since {s.dates[0]}; typical move per observation now: {unite}"


# --- rédaction -------------------------------------------------------------
def _n(v: float) -> str:
    return f"{v:,.0f}" if abs(v) >= 100_000 else f"{v:.2f}" if abs(v) >= 100 else f"{v:.3f}" if abs(v) >= 1 else f"{v:.4g}"


def _recents(s: Serie) -> str:
    dernier = ", ".join(f"{d} {_n(v)}" for d, v in list(zip(s.dates, s.clotures))[-8:])
    an = [i for i, d in enumerate(s.dates) if d > s.dates[-1] - timedelta(days=365)]
    ligne = f"- {s.nom}: {dernier}. Range over the last 12 months: {_n(min(s.bas[i] for i in an))} to {_n(max(s.hauts[i] for i in an))}."
    return ligne + (f" STAND-IN for {s.proche_de}, whose source did not answer: use it for the size of moves, never for the level." if s.proche_de else "")


def _tableau(c: dict[float, float]) -> str:
    etendue = c[90] - c[10]
    decimales = min(8, max(0, 2 - math.floor(math.log10(etendue)))) if etendue > 0 else 3
    return " | ".join(f"p{k:g} {round(v, decimales) + 0.0:,.{decimales}f}" for k, v in c.items())


def _tables(c: dict[float, float], centre: float, duree: int, citees: list[tuple[str, str]], poids: tuple[float, ...] = (1.0,)) -> dict[str, dict[float, float]]:
    """Une seule table, ou plusieurs pour une action : la publication de résultats est de loin ce qui la fait le plus bouger."""
    actions = [(x, p) for (source, x), p in zip(citees, poids) if source == "yahoo" and re.fullmatch(r"[A-Z]{1,5}(?:-[A-Z])?", x) and x not in FONDS]
    if not actions or duree > 45:  # au-delà de deux mois, presque toutes les périodes contiennent une publication
        return {"table": c}
    etaler = lambda k: {p: centre + (v - centre) * k for p, v in c.items()}
    return {"no_results": etaler(0.88), **{f"results_{x}": etaler(0.88 * math.sqrt(1 + 12 * p / max(duree, 1))) for x, p in actions}}


def _lignes(tables: dict[str, dict[float, float]]) -> str:
    if len(tables) == 1:
        return "\n".join(f"Percentiles: {_tableau(t)}" for t in tables.values())
    lignes = ["Table no_results (no company named here has quarterly results still to come before the end of the window): " + _tableau(tables["no_results"])]
    lignes += [f"Table {n} ({n[8:]} has quarterly results still to come before the end of the window): {_tableau(t)}" for n, t in tables.items() if n != "no_results"]
    return "\n".join(lignes + ["Check the date of the next quarterly results of each company before choosing a table. If two of them are due, take the wider table."])


def _implicite(codes: list[str]) -> list[str]:
    lignes = []
    for code in codes:
        if code in IMPLICITES:
            try:
                s = _charger("fred", IMPLICITES[code])
            except DonneesIndisponibles:
                continue
            an = s.clotures[-252:]
            lignes.append(f"- Implied volatility for {code} ({s.nom}): {_n(s.clotures[-1])} on {s.dates[-1]}, average of the last 12 months {_n(sum(an) / len(an))}.")
    return lignes


def fiche(q: Question, dire=lambda texte: None, maintenant: datetime | None = None) -> Fiche | None:
    """Le tableau à donner à Claude, ou None. Ne lève jamais d'erreur : ce n'est qu'une aide."""
    try:
        return _fiche(q, dire, (maintenant or datetime.now(timezone.utc)).date())
    except DonneesIndisponibles as e:
        dire(f"question {q.post_id} : données de la source indisponibles ({e}), Claude cherchera lui-même")
    except Exception as e:  # noqa: BLE001 - un calcul d'appoint ne doit pas empêcher la prévision
        dire(f"question {q.post_id} : calcul sur les données impossible ({type(e).__name__})")
    return None


def _fiche(q: Question, dire, aujourdhui: date) -> Fiche | None:
    citees = series_citees(q)
    if not 1 <= len(citees) <= 2 or q.type == "date" or q.minutes_restantes() < 25:  # trop près de la limite pour attendre une source lente
        return None
    debut, fin = periode(q)
    if fin is None or fin < aujourdhui - timedelta(days=5):
        return None
    codes = [c for _, c in citees]
    try:
        series = [charger(*c) for c in citees]
    except DonneesIndisponibles as e:
        implicites = _implicite(codes)
        if not implicites:
            raise
        dire(f"question {q.post_id} : source principale indisponible ({e}), volatilités implicites seulement")
        return Fiche("\n".join(["The source named in the criteria did not answer our program, so there is no table of past moves. What the options market expects:", *implicites]))
    titre = q.titre.lower()
    blocs, tables = [], {}
    rendement = re.search(r"\breturns?\b|outperform|underperform", titre)
    quand = lambda f: (f"from the last close before {debut} to the last close of the period ending {fin}" if debut else f"from the last close above to {fin}") + f" ({f.duree} trading days still to come)"
    if rendement or (len(series) == 2 and re.search(r"exceed|more than|difference|relative|versus|\bvs\b", titre)):
        a, b = series[0], series[1] if len(series) == 2 else None
        f, acquis, res, detail, poids = ecart_de_rendements(a, b, debut, fin)
        grandeur = f"100 x (end / start - 1) for {codes[0]}" + (f", minus the same for {codes[1]}" if b else "")
        if res is None:
            blocs.append(f"Quantity: {grandeur}, {quand(f)}. The period is over in this data: {acquis:.3f}.")
        else:
            tables = _tables(res, acquis, f.duree, citees, poids)
            deja = f" Already realised by the last close: {acquis:+.2f} points, included below." if f.entamee >= 0 else ""
            blocs.append(f"Quantity: {grandeur}, in percentage points, {quand(f)}.{deja}\n{_lignes(tables)}\nBuilt from {detail}. No trend assumed.")
    else:
        extreme = "max" if re.search(r"\bmax|highest|\bpeak", titre) else "min" if re.search(r"\bmin(?:imum)?\b|lowest", titre) else ""
        # question oui/non du type « va-t-il atteindre... » : la fin de période ne suffit pas, on donne aussi les extrêmes
        aspects = ("", "max", "min") if q.type == "binary" and not extreme and re.search(r"reach|\bhit\b|touch|at any|before|\bby\b|ever", titre) else (extreme,)
        for s, extreme in [(s, e) for s in series for e in aspects]:
            f, res, detail = niveau(s, debut, fin, extreme)
            if res is None:
                blocs.append(f"{s.nom}: the period ending {fin} is already covered by the values above.")
                continue
            sens = {"max": "highest value", "min": "lowest value", "": "value"}[extreme]
            if s.proche_de:
                res = {c: 100 * (v / s.clotures[-1] - 1) for c, v in res.items()}
                blocs.append(f"Quantity: change of the {sens} from the last close, in percent, {quand(f)}.\n{_lignes({'table': res})}\nBuilt from {detail}.")
                continue
            t = {"table": res} if extreme else _tables(res, s.clotures[-1], f.attente + f.duree, [citees[series.index(s)]])
            blocs.append(f"Quantity: {sens} of {s.nom} " + (f"between {debut} and {fin}" if extreme and debut else f"by {fin}" if extreme else f"on {fin}")
                         + f" ({f.attente + f.duree} observations after the last one).\n{_lignes(t)}\nBuilt from {detail}.")
            tables = t if len(series) == 1 else {}
    ancienne = any((aujourdhui - s.dates[-1]).days > 10 + 2.5 * _pas_typique(s.dates) for s in series)
    if ancienne or q.type not in ("numeric", "discrete"):
        tables = {}
    dire(f"question {q.post_id} : données lues à la source ({', '.join(s.nom for s in series)})")
    texte = "\n".join([
        "Computed just now by our own program from the source named in the criteria. It knows the past of the series and nothing about news or scheduled events. "
        "First check that it measures exactly the quantity asked (same series, same dates, same formula, same unit). If it does, start from these percentiles.",
        "", "Latest values:", *[_recents(s) for s in series], *_implicite(codes), "",
        "\n\n".join(blocs), "",
        "Holidays are not removed from the day count. For a window of m days instead of n, multiply the distances to the median by the square root of m/n."])
    return Fiche(texte, tables)


def etat() -> list[str]:
    """Pour l'essai : chaque source répond-elle depuis GitHub ?"""
    lignes = []
    for nom, source, code in (("Yahoo Finance", "yahoo", "ES=F"), ("Nasdaq", "nasdaq", "NVDA"), ("FRED", "fred", "DGS10"), ("CBOE", "cboe", "VIX")):
        try:
            lignes.append(f"source de données {nom} : lisible (dernier jour {_charger(source, code).dates[-1]:%d/%m/%Y})")
        except DonneesIndisponibles as e:
            lignes.append(f"source de données {nom} : ne répond pas ({e}), le robot fera sans")
    return lignes
