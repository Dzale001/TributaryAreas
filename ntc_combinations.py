"""Combinazioni di carico NTC 2018 (§2.5.3, Tab. 2.5.I, Tab. 2.6.I).

Il modulo calcola solo i COEFFICIENTI: sono poi applicati ai valori
caratteristici (superficiali o lineari) già calcolati dall'applicazione.
"""

# ψ0, ψ1, ψ2 (Tab. 2.5.I)
PSI_CATEGORIE = {
    "A - Residenziale":                  (0.7, 0.5, 0.3),
    "B - Uffici":                        (0.7, 0.5, 0.3),
    "C - Affollamento":                  (0.7, 0.7, 0.6),
    "D - Commerciale":                   (0.7, 0.7, 0.6),
    "E - Biblioteche, archivi, magazz.": (1.0, 0.9, 0.8),
    "F - Rimesse (≤ 30 kN)":             (0.7, 0.7, 0.6),
    "G - Rimesse (> 30 kN)":             (0.7, 0.5, 0.3),
    "H - Coperture":                     (0.0, 0.0, 0.0),
}
PSI_VENTO = (0.6, 0.2, 0.0)
PSI_NEVE = {
    "≤ 1000 m s.l.m.": (0.5, 0.2, 0.0),
    "> 1000 m s.l.m.": (0.7, 0.5, 0.2),
}

# γ (Tab. 2.6.I): (favorevole, sfavorevole)
GAMMA = {
    "EQU": {"G1": (0.9, 1.1), "G2": (0.0, 1.5), "Q": (0.0, 1.5)},
    "STR": {"G1": (1.0, 1.3), "G2": (0.0, 1.5), "Q": (0.0, 1.5)},
    "GEO": {"G1": (1.0, 1.0), "G2": (0.0, 1.3), "Q": (0.0, 1.3)},
}

COMBINAZIONI = {
    "SLU (fondamentale)":   "SLU",
    "SLE rara":             "RARA",
    "SLE frequente":        "FREQ",
    "SLE quasi permanente": "QP",
    "Sismica (SLV/SLD)":    "SISM",
}

VARIABILI = ("Q", "Qv", "Qn")
NOMI = {"Q": "Sovraccarico", "Qv": "Vento", "Qn": "Neve"}
AUTO = "auto"


def _psi(azione, categoria, quota_neve):
    if azione == "Q":
        return PSI_CATEGORIE[categoria]
    if azione == "Qv":
        return PSI_VENTO
    return PSI_NEVE[quota_neve]


def _coeff_fissata_dominante(dominante, attive, comb, g, idx, categoria, quota_neve):
    """Coefficienti per una scelta precisa di azione variabile dominante."""
    if comb == "SLU":
        cg1, cg2 = g["G1"][idx], g["G2"][idx]
    else:
        cg1 = cg2 = 1.0
    coeff = {"G1": cg1, "G2": cg2}

    for nome in VARIABILI:
        if not attive[nome]:
            coeff[nome] = 0.0
            continue
        psi0, psi1, psi2 = _psi(nome, categoria, quota_neve)
        dom = (nome == dominante)
        if comb == "SLU":
            # le variabili sono sempre sfavorevoli rispetto alla verifica
            c = g["Q"][1] * (1.0 if dom else psi0)
        elif comb == "RARA":
            c = 1.0 if dom else psi0
        elif comb == "FREQ":
            c = psi1 if dom else psi2
        else:                       # QP e sismica: tutte con ψ2, nessuna dominante
            c = psi2
        coeff[nome] = c

    # Cat. H (coperture solo manutenzione): il sovraccarico non è concomitante
    # con neve e vento (NTC Tab. 3.1.II). Le combinazioni sono alternative:
    #  - Q dominante  -> solo Q (neve e vento esclusi)
    #  - altrimenti   -> Q escluso (ψ = 0)
    if categoria.startswith("H") and attive["Q"]:
        if dominante == "Q":
            coeff["Qv"] = coeff["Qn"] = 0.0
        else:
            coeff["Q"] = 0.0
    return coeff


def calcola_coefficienti(valori, *, combinazione="SLU (fondamentale)",
                         dominante=AUTO, categoria="A - Residenziale",
                         quota_neve="≤ 1000 m s.l.m.", approccio="STR",
                         favorevole=False, g_come="G2"):
    """
    valori: dict {"G": ..., "Q": ..., "Qv": ..., "Qn": ...} (valori caratteristici,
            kN/m²). G è il totale dei permanenti, attribuito a G1 o G2 con `g_come`.
            Vento con segno: positivo = pressione, negativo = depressione.

    Regola di segno: un'azione variabile entra nella combinazione solo se agisce
    nel verso della verifica. Verifica normale (favorevole=False): conta se > 0.
    Verifica con permanenti favorevoli (es. sollevamento): conta solo se < 0
    (depressione del vento).

    dominante: "Q", "Qv", "Qn" oppure AUTO (sceglie la più gravosa).

    Restituisce (coeff, dominante_usata) con coeff = {"G1","G2","Q","Qv","Qn"}.
    """
    comb = COMBINAZIONI.get(combinazione, combinazione)
    g = GAMMA[approccio]
    idx = 0 if favorevole else 1

    var = {n: valori.get(n, 0.0) for n in VARIABILI}
    attive = {n: (var[n] < 0 if favorevole else var[n] > 0) for n in VARIABILI}

    def totale(coeff):
        gk = valori.get("G", 0.0)
        t = coeff["G1" if g_come == "G1" else "G2"] * gk
        return t + sum(coeff[n] * var[n] for n in VARIABILI)

    candidate = [n for n in VARIABILI if attive[n]]

    # QP e sismica non hanno dominante
    if comb in ("QP", "SISM") or not candidate:
        coeff = _coeff_fissata_dominante(None, attive, comb, g, idx, categoria, quota_neve)
        return coeff, None

    if dominante != AUTO and dominante in candidate:
        coeff = _coeff_fissata_dominante(dominante, attive, comb, g, idx, categoria, quota_neve)
        return coeff, dominante

    # automatica (o dominante scelta non attiva): la combinazione più gravosa
    scelta = None
    for n in candidate:
        c = _coeff_fissata_dominante(n, attive, comb, g, idx, categoria, quota_neve)
        t = totale(c)
        if scelta is None or (t < scelta[0] if favorevole else t > scelta[0]):
            scelta = (t, n, c)
    return scelta[2], scelta[1]