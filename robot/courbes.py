"""Transforme les réponses chiffrées en courbes de probabilité acceptées par Metaculus.

Une courbe est la liste des probabilités cumulées en nb_valeurs + 1 points répartis entre
la borne basse et la borne haute de la question. Les règles appliquées ici sont celles que
le site vérifie à la réception (questions/serializers/common.py, code public de Metaculus).
"""
from __future__ import annotations

import math


class CourbeInvalide(ValueError):
    pass


def vers_position(valeur: float, mini: float, maxi: float, zero: float | None) -> float:
    """Valeur réelle -> position sur l'axe (0 = borne basse, 1 = borne haute)."""
    if zero is None:
        return (valeur - mini) / (maxi - mini)
    rapport = (maxi - zero) / (mini - zero)
    interieur = 1 + (valeur - mini) * (rapport - 1) / (maxi - mini)
    return math.log(max(interieur, 1e-9)) / math.log(rapport)


def vers_valeur(position: float, mini: float, maxi: float, zero: float | None) -> float:
    if zero is None:
        return mini + (maxi - mini) * position
    rapport = (maxi - zero) / (mini - zero)
    return mini + (maxi - mini) * (rapport ** position - 1) / (rapport - 1)


def _courbe_lisse(points: list[tuple[float, float]]):
    """Interpolation cubique monotone (Fritsch-Carlson) : lisse et jamais décroissante."""
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    n = len(xs)
    h = [xs[i + 1] - xs[i] for i in range(n - 1)]
    s = [(ys[i + 1] - ys[i]) / h[i] for i in range(n - 1)]

    def bord(h0, h1, s0, s1):
        v = ((2 * h0 + h1) * s0 - h0 * s1) / (h0 + h1)
        if v * s0 <= 0:
            return 0.0
        return 3 * s0 if s0 * s1 <= 0 and abs(v) > 3 * abs(s0) else v

    if n == 2:
        d = [s[0], s[0]]
    else:
        d = [bord(h[0], h[1], s[0], s[1])]
        for i in range(1, n - 1):
            if s[i - 1] * s[i] <= 0:
                d.append(0.0)
            else:
                p1, p2 = 2 * h[i] + h[i - 1], h[i] + 2 * h[i - 1]
                d.append((p1 + p2) / (p1 / s[i - 1] + p2 / s[i]))
        d.append(bord(h[-1], h[-2], s[-1], s[-2]))

    def f(x: float) -> float:
        if x <= xs[0]:
            return ys[0]
        if x >= xs[-1]:
            return ys[-1]
        i = max(j for j in range(n - 1) if xs[j] <= x)
        t = (x - xs[i]) / h[i]
        return (ys[i] * (1 + 2 * t) * (1 - t) ** 2 + h[i] * d[i] * t * (1 - t) ** 2
                + ys[i + 1] * t * t * (3 - 2 * t) + h[i] * d[i + 1] * t * t * (t - 1))
    return f


def normaliser(brute: list[float], min_ouvert: bool, max_ouvert: bool) -> list[float]:
    """Donne à chaque pas la masse minimale exigée et plafonne les pics."""
    n = len(brute) - 1
    bas = 0.0 if min_ouvert else brute[0]
    haut = 1.0 if max_ouvert else brute[-1]
    if haut - bas <= 1e-6:
        raise CourbeInvalide("toute la probabilité tombe hors des bornes fermées")
    f = [(v - bas) / (haut - bas) for v in brute]
    plancher = 0.0102  # le site exige 0,01 réparti sur les pas ; 2 % de marge pour les arrondis
    cote = 0.0012
    dessous = f[0] * (1 - plancher - 2 * cote) + cote if min_ouvert else 0.0
    dessus = (1 - f[-1]) * (1 - plancher - 2 * cote) + cote if max_ouvert else 0.0
    dedans = 1 - dessous - dessus - plancher
    masses = [max(0.0, f[i + 1] - f[i]) for i in range(n)]
    total = sum(masses)
    if total <= 1e-9:
        masses, total = [1.0] * n, float(n)
    mini = plancher / n
    plafond = min(1.0, 0.2 * 200 / n) * 0.97 - mini
    # ce qui dépasse le plafond déborde d'abord sur les pas voisins, là où la prévision vise
    pas = [m / total * dedans for m in masses]
    for i in sorted(range(n), key=lambda k: -pas[k]):
        surplus, distance = pas[i] - plafond, 1
        if surplus <= 0:
            continue
        pas[i] = plafond
        while surplus > 1e-15 and distance < n:
            voisins = [j for j in (i - distance, i + distance) if 0 <= j < n and pas[j] < plafond]
            for rang, j in enumerate(voisins):
                pris = min(plafond - pas[j], surplus / (len(voisins) - rang))
                pas[j] += pris
                surplus -= pris
            distance += 1
        if surplus > 1e-9:
            raise CourbeInvalide("pic impossible à répartir")
    courbe, cumul = [dessous], dessous
    for p in pas:
        cumul += p + mini
        courbe.append(cumul)
    courbe = [round(v, 10) for v in courbe]
    if not min_ouvert:
        courbe[0] = 0.0
    if not max_ouvert:
        courbe[-1] = 1.0
    verifier(courbe, min_ouvert, max_ouvert)
    return courbe


def verifier(cdf: list[float], min_ouvert: bool, max_ouvert: bool) -> None:
    """Exactement les contrôles faits par le site."""
    n = len(cdf) - 1
    pas = [round(round(b, 10) - round(a, 10), 9) for a, b in zip(cdf, cdf[1:])]
    if min(pas) < round(0.01 / n, 9):
        raise CourbeInvalide(f"un pas est trop petit ({min(pas)})")
    if max(pas) > 0.2 * 200 / n:
        raise CourbeInvalide(f"un pas est trop grand ({max(pas)})")
    if (min_ouvert and cdf[0] < 0.001) or (not min_ouvert and cdf[0] != 0.0):
        raise CourbeInvalide(f"borne basse incorrecte ({cdf[0]})")
    if (max_ouvert and cdf[-1] > 0.999) or (not max_ouvert and cdf[-1] != 1.0):
        raise CourbeInvalide(f"borne haute incorrecte ({cdf[-1]})")


def _lire_centiles(centiles: dict, mini: float, maxi: float) -> list[tuple[float, float]]:
    paires = sorted((float(c), float(v)) for c, v in centiles.items())
    if len(paires) < 5 or any(not math.isfinite(v) for _, v in paires):
        raise CourbeInvalide("percentiles are missing or are not numbers")
    if any(b[1] < a[1] for a, b in zip(paires, paires[1:])):
        raise CourbeInvalide("percentiles must never decrease")
    marge = 0.5 * (maxi - mini)
    if paires[-1][1] < mini - marge or paires[0][1] > maxi + marge:
        raise CourbeInvalide(f"the whole forecast lies far outside the question range {mini:g} to {maxi:g}: check the unit")
    return paires


def depuis_centiles(centiles: dict, mini: float, maxi: float, min_ouvert: bool, max_ouvert: bool,
                    zero: float | None = None, nb_valeurs: int = 200) -> list[float]:
    """centiles : {1: valeur, 5: valeur, ..., 99: valeur} dans l'unité de la question."""
    if zero is not None and not (zero < mini or zero > maxi):
        zero = None
    paires = _lire_centiles(centiles, mini, maxi)
    etendue = maxi - mini
    xs = []
    for _, v in paires:
        x = vers_position(min(max(v, mini - 3 * etendue), maxi + 3 * etendue), mini, maxi, zero)
        if not min_ouvert:
            x = max(x, 0.4 / nb_valeurs)  # une valeur égale au minimum compte dans le premier pas
        if not max_ouvert:
            x = min(x, 1 - 0.4 / nb_valeurs)
        xs.append(x)
    # valeurs répétées (« 40 % de chances que ça reste exactement à 4,25 ») : la masse doit
    # finir juste avant la valeur, car le site compte un point de grille avec le pas d'avant
    ecart = 1e-6
    for i in range(len(xs) - 2, -1, -1):
        xs[i] = min(xs[i], xs[i + 1] - ecart)
    points = [(x, c / 100) for x, (c, _) in zip(xs, paires)]
    x0, p0 = points[0]
    x1, p1 = points[-1]
    if min_ouvert:
        if x0 > 0:
            points.insert(0, (0.0 if x0 > ecart else x0 - ecart, p0 / 2))
    else:
        points = [(0.0, 0.0)] + [p for p in points if p[0] > 0]
    if max_ouvert:
        if x1 < 1:
            points.append((1.0 if x1 < 1 - ecart else x1 + ecart, 1 - (1 - p1) / 2))
    else:
        points = [p for p in points if p[0] < 1] + [(1.0, 1.0)]
    f = _courbe_lisse(points)
    brute, haut = [], 0.0
    for i in range(nb_valeurs + 1):
        haut = min(1.0, max(haut, f(i / nb_valeurs)))
        brute.append(haut)
    return normaliser(brute, min_ouvert, max_ouvert)


def elargir(centiles: dict, facteur: float) -> dict:
    """Même médiane, écarts multipliés par facteur."""
    paires = sorted((float(c), float(v)) for c, v in centiles.items())
    milieu = min(paires, key=lambda p: abs(p[0] - 50))[1]
    return {c: milieu + (v - milieu) * facteur for c, v in paires}


def depuis_valeurs(probas: list[float], dessous: float, dessus: float, min_ouvert: bool, max_ouvert: bool) -> list[float]:
    """Question à valeurs séparées : une probabilité par valeur, plus ce qui tombe hors des bornes."""
    masses = [max(0.0, float(p)) for p in probas]
    bas = max(0.0, float(dessous)) if min_ouvert else 0.0
    haut = max(0.0, float(dessus)) if max_ouvert else 0.0
    total = bas + haut + sum(masses)
    if not math.isfinite(total) or not 0.8 <= total <= 1.25:
        raise CourbeInvalide(f"the probabilities add up to {total:.3f} instead of 1")
    cumul = bas / total
    brute = [cumul]
    for m in masses:
        cumul += m / total
        brute.append(min(1.0, cumul))
    return normaliser(brute, min_ouvert, max_ouvert)


def moyenne(courbes: list[list[float]], poids: list[float] | None = None) -> list[float]:
    poids = poids or [1.0] * len(courbes)
    return [round(sum(p * v for p, v in zip(poids, vs)) / sum(poids), 10) for vs in zip(*courbes)]


def quantile(cdf: list[float], p: float, mini: float, maxi: float, zero: float | None) -> float:
    n = len(cdf) - 1
    if zero is not None and not (zero < mini or zero > maxi):
        zero = None
    if p <= cdf[0]:
        return mini
    for i in range(n):
        if cdf[i + 1] >= p:
            return vers_valeur((i + (p - cdf[i]) / (cdf[i + 1] - cdf[i])) / n, mini, maxi, zero)
    return maxi
