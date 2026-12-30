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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://cocproxy.royaleapi.dev/v1"  # inoltra a Supercell da un indirizzo fisso
CLAN = "#2JYL98QRL"
QUI = Path(__file__).resolve().parent
GIORNI = 10  # quanti se ne conservano
MASSIMO = 8  # difese in una giornata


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


def voce(b, attacco):
    s, p = b["stars"], b["destructionPercentage"]
    n = abs(b["trophies"]) if "trophies" in b else trofei(s, p)
    v = {"trophies": n if attacco else -n, "stars": s, "destructionPercentage": p}
    if b.get("opponentName"):
        v["opponent"] = {"name": b["opponentName"]}
    return v


def scheda(stato, d, tag):
    return stato["battaglie"].setdefault(d, {}).setdefault(tag, {"attacchi": {}, "difese": {}})


def dal_gruppo(stato, tag, player):
    """Registro del gruppo: ha trofei e orario, quindi il giorno è certo. False se il gioco non lo dà."""
    trovato = False
    for quale in ("current", "previous"):
        gruppo, stagione = player.get(quale + "LeagueGroupTag"), player.get(quale + "LeagueSeasonId")
        if not gruppo or not stagione:
            continue
        try:
            g = chiedi(f"/leaguegroup/{codice(gruppo)}/{stagione}?playerTag={codice(tag)}")
        except Errore as e:
            if quale == "current" and not str(e).startswith("404"):
                raise
            continue
        for lista, lato in (("attackLogs", "attacchi"), ("defenseLogs", "difese")):
            for b in g.get(lista) or []:
                if not b.get("creationTime"):
                    return False
                trovato = True
                scheda(stato, giorno(orario(b["creationTime"])), tag)[lato][b["creationTime"][:15] + b["opponentPlayerTag"]] = voce(b, lato == "attacchi")
    return trovato


def dal_registro(stato, tag, battaglie, ora):
    """Riserva: il registro battaglie non ha l'orario. Una battaglia nuova è avvenuta dopo la lettura precedente."""
    chiave = lambda b: "|".join(str(b.get(k, "")) for k in ("attack", "opponentPlayerTag", "stars", "destructionPercentage"))
    adesso = {chiave(b): b for b in battaglie}
    prima = stato["viste"].get(tag)
    oggi = giorno(ora)
    stato["viste"][tag] = {"quando": ora.isoformat(timespec="seconds"), "chiavi": sorted(adesso)}
    if not prima:  # prima lettura: di quelle già presenti non si sa il giorno
        scheda(stato, oggi, tag)["incerta"] = True
        return
    nuove = [k for k in adesso if k not in prima["chiavi"]]
    ultima = giorno(datetime.fromisoformat(prima["quando"]))
    if ultima != oggi or (nuove and not set(adesso) & set(prima["chiavi"])):
        # Il cambio di giornata è caduto tra le due letture, o il registro si è svuotato: il giorno non è certo.
        if nuove:
            scheda(stato, ultima, tag)["incerta"] = scheda(stato, oggi, tag)["incerta"] = True
        return
    for k in nuove:
        b = adesso[k]
        scheda(stato, oggi, tag)["attacchi" if b["attack"] else "difese"][k] = voce(b, b["attack"])


def leggi(stato, tag, ora):
    player = chiedi("/players/" + codice(tag))
    log = chiedi(f"/players/{codice(tag)}/battlelog")
    log = log if isinstance(log, list) else log.get("items", [])
    leggenda = [b for b in log if str(b.get("battleType", "")).upper() == "LEGEND"]
    if not leggenda:
        return False
    if not dal_gruppo(stato, tag, player):
        dal_registro(stato, tag, leggenda, ora)
    # Trofei a inizio giornata = trofei di adesso meno le battaglie di oggi. Valgono solo se non sono cambiati durante la lettura.
    oggi = giorno(ora)
    g = scheda(stato, oggi, tag)
    if not g.get("incerta") and chiedi("/players/" + codice(tag))["trophies"] == player["trophies"]:
        inizio = player["trophies"] - somma(g["attacchi"]) - somma(g["difese"])
        g["inizio"] = sorted({*g.get("inizio", []), inizio})
    return True


def somma(battaglie):
    return sum(b["trophies"] for b in battaglie.values())


def chiudi(oggi, domani):
    """Difese assegnate dal gioco in una giornata finita. None se i trofei non bastano a dirlo."""
    if oggi.get("incerta") or not domani or len(oggi.get("inizio", [])) != 1 or len(domani.get("inizio", [])) != 1:
        return None
    mancano = MASSIMO - len(oggi["difese"])
    tolti = oggi["inizio"][0] + somma(oggi["attacchi"]) + somma(oggi["difese"]) - domani["inizio"][0]
    if tolti == 0:
        return []
    if mancano <= 0 or not 0 < tolti <= 40 * mancano:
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
    p = chiedi("/players/" + codice(tag))
    print({k: v for k, v in p.items() if k in ("name", "trophies", "leagueTier") or "League" in k})
    log = chiedi(f"/players/{codice(tag)}/battlelog")
    log = log if isinstance(log, list) else log.get("items", [])
    print("registro battaglie:", len(log), "campi:", sorted({k for b in log for k in b}))
    for b in log:
        if str(b.get("battleType", "")).upper() == "LEGEND":
            print({k: v for k, v in b.items() if "oot" not in k and k != "armyShareCode"})
    stato = {"battaglie": {}, "viste": {}}
    print("registro del gruppo:", dal_gruppo(stato, tag, p))
    for d, g in sorted(stato["battaglie"].items()):
        print(d, "attacchi", len(g[tag]["attacchi"]), somma(g[tag]["attacchi"]), "difese", len(g[tag]["difese"]), somma(g[tag]["difese"]))


if __name__ == "__main__":
    if not os.environ.get("COC_KEY", "").strip():
        sys.exit("Manca la chiave: va messa nei segreti di GitHub con il nome COC_KEY.")
    try:
        prova(sys.argv[2]) if sys.argv[1:2] == ["prova"] else raccogli()
    except Errore as e:
        sys.exit(f"Il gioco non risponde: {e}. Con 403 la chiave è sbagliata o non autorizza l'indirizzo.")
