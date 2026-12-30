"""Raccoglie le difese di Leggenda del clan dall'API ufficiale di Clash of Clans.

Scrive difese.json (lo legge l'app) e stato.json (memoria tra una lettura e l'altra).
Avvio:  COC_KEY=... python raccogli.py            raccolta normale
        COC_KEY=... python raccogli.py prova TAG  mostra cosa risponde il gioco per un giocatore

Regola: nessuna stima. Una difesa che non risulta dal registro si aggiunge solo se la dicono i trofei
di inizio giornata di due giorni di fila; se i conti non tornano la giornata resta parziale.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://cocproxy.royaleapi.dev/v1"  # inoltra a Supercell da un indirizzo fisso
CLAN = "#2JYL98QRL"
QUI = Path(__file__).resolve().parent
GIORNI = 10  # quanti se ne conservano
MASSIMO = 8  # difese in una giornata
LEGGENDA_1 = 105000036


class Errore(Exception):
    pass


def chiedi(percorso):
    req = urllib.request.Request(API + percorso, headers={
        "Authorization": "Bearer " + os.environ["COC_KEY"].strip(), "Accept": "application/json", "User-Agent": "difese-clan"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            motivo = json.load(e).get("reason", "")
        except ValueError:
            motivo = ""
        raise Errore(f"{e.code} {motivo}") from None
    except (OSError, ValueError) as e:
        raise Errore(type(e).__name__) from None


def codice(tag):
    return urllib.parse.quote(tag, safe="")


def giorno(t):
    """La giornata di Leggenda comincia alle 5:00 UTC."""
    return (t - timedelta(hours=5)).date().isoformat()


def orario(testo):
    return datetime.strptime(testo[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)


def trofei(stelle, percento):
    """Regola del gioco, uguale in tutte le 4125 battaglie vere controllate."""
    if stelle == 3:
        return 40
    if stelle == 2:
        return 16 + (percento - 50) // 3
    if stelle == 1:
        return 5 + (percento - 1) // 9
    return percento // 10


def voce(b):
    n = trofei(b["stars"], b["destructionPercentage"])
    return {"trophies": n if b["attack"] else -n, "stars": b["stars"], "destructionPercentage": b["destructionPercentage"],
            "opponent": {"name": b.get("opponentName") or "Sconosciuto"}}


def scheda(stato, d, tag):
    return stato["battaglie"].setdefault(d, {}).setdefault(tag, {"attacchi": {}, "difese": {}})


def registro(tag):
    r = chiedi(f"/players/{codice(tag)}/battlelog")
    return r if isinstance(r, list) else r.get("items", [])


def aggiungi(stato, tag, log):
    """Il registro tiene le ultime 50 battaglie di ogni tipo. Se tra una lettura e l'altra ne sono uscite, la giornata ha un buco."""
    if not log:
        return
    quando = [b["battleTimestamp"][:15] for b in log]
    vista = stato["viste"].get(tag)
    if not vista or min(quando) > vista:
        for t in {vista or min(quando), min(quando)}:
            scheda(stato, giorno(orario(t)), tag)["buco"] = True
    stato["viste"][tag] = max(quando + [vista or ""])
    for b, t in zip(log, quando):
        if b["battleType"].upper() == "LEGEND":
            scheda(stato, giorno(orario(t)), tag)["attacchi" if b["attack"] else "difese"][t + b["opponentPlayerTag"]] = voce(b)


def leggi(stato, tag, ora):
    player = chiedi("/players/" + codice(tag))
    if player.get("leagueTier", {}).get("id") != LEGGENDA_1:
        return False
    aggiungi(stato, tag, registro(tag))
    # Trofei a inizio giornata = trofei di adesso meno le battaglie di oggi. Si scarta la lettura se cambiano nel frattempo.
    if chiedi("/players/" + codice(tag))["trophies"] == player["trophies"]:
        g = scheda(stato, giorno(ora), tag)
        g.setdefault("inizio", {})[str(len(g["attacchi"]) + len(g["difese"]))] = player["trophies"] - somma(g["attacchi"]) - somma(g["difese"])
    return True


def somma(battaglie):
    return sum(b["trophies"] for b in battaglie.values())


def inizio(g):
    """Il valore su cui concorda più di metà delle letture della giornata, altrimenti None."""
    letture = list(g.get("inizio", {}).values()) if g and not g.get("buco") else []
    valore, volte = Counter(letture).most_common(1)[0] if letture else (None, 0)
    return valore if volte * 2 > len(letture) else None


def chiudi(oggi, domani):
    """Difese assegnate dal gioco in una giornata finita. None se i trofei non bastano a dirlo."""
    da, a = inizio(oggi), inizio(domani)
    if da is None or a is None:
        return None
    mancano = MASSIMO - len(oggi["difese"])
    tolti = da + somma(oggi["attacchi"]) + somma(oggi["difese"]) - a
    if tolti == 0:
        return []
    if not 0 < tolti <= 40 * mancano:
        return None
    base, resto = divmod(tolti, mancano)
    return [-(base + (i < resto)) for i in range(mancano)]


def risultato(stato, adesso):
    fuori = {}
    for d, giocatori in sorted(stato["battaglie"].items()):
        dopo = stato["battaglie"].get((datetime.fromisoformat(d) + timedelta(days=1)).date().isoformat(), {})
        for tag, g in sorted(giocatori.items()):
            difese, su = [g["difese"][k] for k in sorted(g["difese"])], MASSIMO
            if d < giorno(adesso) and len(difese) < MASSIMO:
                tolte = chiudi(g, dopo.get(tag))
                if tolte == []:
                    su = len(difese)
                elif tolte:
                    difese = difese + [{"trophies": n, "gioco": True} for n in tolte]
            if difese:
                fuori.setdefault(d, {})[tag] = {"su": su, "difese": difese}
    return fuori


def salva(nome, dati):
    file = QUI / nome
    testo = json.dumps(dati, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if not file.exists() or file.read_text(encoding="utf-8") != testo:
        file.write_text(testo, encoding="utf-8", newline="\n")


def raccogli(ora=None):
    ora = ora or datetime.now(timezone.utc)
    file = QUI / "stato.json"
    stato = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"battaglie": {}, "viste": {}}
    membri = [m["tag"] for m in chiedi("/clans/" + codice(CLAN))["memberList"]]

    def uno(tag):
        try:
            return leggi(stato, tag, ora)
        except Errore as e:
            print(f"{tag}: {e}")
            return None

    with ThreadPoolExecutor(4) as p:
        esiti = list(p.map(uno, membri))
    limite = giorno(ora - timedelta(days=GIORNI))
    stato["battaglie"] = {d: v for d, v in stato["battaglie"].items() if d > limite}
    stato["viste"] = {t: v for t, v in stato["viste"].items() if t in membri}
    salva("stato.json", stato)
    salva("difese.json", risultato(stato, ora))
    print(f"{len(membri)} membri, {esiti.count(True)} in Leggenda, {esiti.count(None)} non letti")
    if membri and esiti.count(None) == len(membri):
        sys.exit("Nessun giocatore letto.")


def prova(tag):
    tag = "#" + tag.strip("#").upper()
    p, log, stato = chiedi("/players/" + codice(tag)), registro(tag), {"battaglie": {}, "viste": {}}
    aggiungi(stato, tag, log)
    print(p["name"], p["trophies"], p.get("leagueTier", {}).get("name"), "- registro:", len(log), "battaglie, campi", sorted({k for b in log for k in b}))
    for d, g in sorted(stato["battaglie"].items()):
        print(d, "attacchi", len(g[tag]["attacchi"]), somma(g[tag]["attacchi"]), "difese", len(g[tag]["difese"]), somma(g[tag]["difese"]), "incompleta" if g[tag].get("buco") else "")


if __name__ == "__main__":
    if not os.environ.get("COC_KEY", "").strip():
        sys.exit("Manca la chiave: va messa nei segreti di GitHub con il nome COC_KEY.")
    try:
        prova(sys.argv[2]) if sys.argv[1:2] == ["prova"] else raccogli()
    except Errore as e:
        sys.exit(f"Il gioco non risponde: {e}. Con 403 la chiave è sbagliata o non autorizza l'indirizzo.")
