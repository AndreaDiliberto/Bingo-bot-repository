import hmac
import json
import math
import os
import random
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import discord
from flask import Flask, jsonify, request
import matplotlib

matplotlib.use("Agg")  # Grafici senza interfaccia grafica
import matplotlib.pyplot as plt

# ---------------------------------------------------------------------------
# Configurazione
# ---------------------------------------------------------------------------
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
BOT_API_TOKEN = os.getenv("BOT_API_TOKEN", "")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
STATS_FILE = Path(os.getenv("STATS_FILE", "stats.json"))
STATE_FILE = Path(os.getenv("STATE_FILE", "bot_state.json"))

app = Flask(__name__)

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

state_lock = threading.Lock()
stats_lock = threading.Lock()


def _default_stats():
    return {
        "totale_partite": 0,
        "vittorie_file": {},
        "posizioni": [],
        "partite_senza_bingo": 0,
        "game_ids": [],
    }


def carica_statistiche():
    if not STATS_FILE.exists():
        return _default_stats()
    try:
        with STATS_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
        defaults = _default_stats()
        if isinstance(data, dict):
            defaults.update(data)
        return defaults
    except Exception as exc:
        print(f"Errore caricamento statistiche: {exc}")
        return _default_stats()


def salva_statistiche(stats):
    temp_file = STATS_FILE.with_suffix(STATS_FILE.suffix + ".tmp")
    try:
        with temp_file.open("w", encoding="utf-8") as file:
            json.dump(stats, file, indent=4, ensure_ascii=False)
        temp_file.replace(STATS_FILE)
    except Exception as exc:
        print(f"Errore salvataggio statistiche: {exc}")


def carica_stato():
    if not STATE_FILE.exists():
        return {"fila_prossima": None}
    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            data = json.load(file)
        return {"fila_prossima": data.get("fila_prossima")}
    except Exception as exc:
        print(f"Errore caricamento stato bot: {exc}")
        return {"fila_prossima": None}


def salva_stato():
    temp_file = STATE_FILE.with_suffix(STATE_FILE.suffix + ".tmp")
    try:
        with temp_file.open("w", encoding="utf-8") as file:
            json.dump(stato_bot, file, indent=4)
        temp_file.replace(STATE_FILE)
    except Exception as exc:
        print(f"Errore salvataggio stato bot: {exc}")


stato_bot = carica_stato()


def conteggio_file(minimo: int, massimo: int) -> int:
    """Cinque numeri per fila, distribuiti per colonne come nel vecchio schema."""
    totale_numeri = massimo - minimo + 1
    return math.ceil(totale_numeri / 5)


def crea_file(minimo: int, massimo: int):
    """Crea le file dinamicamente per qualsiasi intervallo valido."""
    numero_file = conteggio_file(minimo, massimo)
    file = {}
    for indice in range(numero_file):
        numero_fila = indice + 1
        numeri = [
            minimo + indice + numero_file * colonna
            for colonna in range(5)
            if minimo + indice + numero_file * colonna <= massimo
        ]
        file[numero_fila] = set(numeri)
    return file


def trova_prima_fila_bingo(sequenza, minimo: int, massimo: int):
    """Restituisce (fila, ultimo_numero, posizione), oppure (None, None, None)."""
    file = crea_file(minimo, massimo)
    numeri_usciti = set()

    for posizione, numero in enumerate(sequenza, start=1):
        numeri_usciti.add(numero)
        for numero_fila, numeri_fila in file.items():
            if numeri_fila.issubset(numeri_usciti):
                return numero_fila, numero, posizione

    return None, None, None


def prepara_sequenza(minimo: int, massimo: int, fila_obiettivo):
    """Genera una sequenza casuale, oppure una sequenza randomizzata con fila obiettivo.

    Non esistono numeri bloccati: l'intera sequenza viene preparata prima
    dell'inizio dell'estrazione e non viene più modificata dall'app.
    Ritorna (sequenza, fila_programmata, avviso_fallback).
    """
    numeri = list(range(minimo, massimo + 1))
    random.shuffle(numeri)

    if fila_obiettivo is None:
        return numeri, None, None

    file = crea_file(minimo, massimo)
    numero_file = len(file)

    # Una fila non valida non deve mai bloccare l'app: si usa la sequenza
    # casuale già generata e si restituisce un avviso da pubblicare su Discord.
    if fila_obiettivo < 1 or fila_obiettivo > numero_file:
        avviso = (
            f"La fila richiesta ({fila_obiettivo}) non è valida per "
            f"l'intervallo {minimo}-{massimo}: sono disponibili le file "
            f"da 1 a {numero_file}. Questa partita userà una sequenza casuale."
        )
        return numeri, None, avviso

    numeri_obiettivo = list(file[fila_obiettivo])
    random.shuffle(numeri_obiettivo)

    # Per impedire che un'altra fila completi il Bingo prima di quella scelta,
    # teniamo un numero casuale di ogni altra fila oltre il punto di vittoria.
    numeri_riservati = set()
    numeri_sicuri = []
    obiettivo_set = set(numeri_obiettivo)

    for numero_fila, numeri_fila in file.items():
        if numero_fila == fila_obiettivo:
            continue
        altri = list(numeri_fila)
        numero_riservato = random.choice(altri)
        numeri_riservati.add(numero_riservato)
        numeri_sicuri.extend(numero for numero in altri if numero != numero_riservato)

    # Il punto di completamento è casuale: da quando la fila è completa
    # nessun'altra fila può esserlo, perché per ognuna manca un numero riservato.
    posizione_vittoria_massima = len(numeri_obiettivo) + len(numeri_sicuri)
    posizione_vittoria = random.randint(
        len(numeri_obiettivo), posizione_vittoria_massima
    )
    filler_da_anticipare = posizione_vittoria - len(numeri_obiettivo)
    filler = random.sample(numeri_sicuri, filler_da_anticipare)

    # L'ultimo numero della fila obiettivo viene messo alla posizione di vittoria.
    ultimo_obiettivo = numeri_obiettivo.pop()
    prefisso = numeri_obiettivo + filler
    random.shuffle(prefisso)
    prefisso.append(ultimo_obiettivo)

    numeri_usati = set(prefisso)
    coda = [numero for numero in numeri if numero not in numeri_usati]
    random.shuffle(coda)
    sequenza = prefisso + coda

    # Controlli finali: intervallo completo, nessuna ripetizione e fila richiesta
    # prima di tutte le altre.
    if len(sequenza) != len(numeri) or len(set(sequenza)) != len(numeri):
        raise RuntimeError("Errore interno: sequenza con numeri mancanti o ripetuti.")
    if set(sequenza) != set(numeri):
        raise RuntimeError("Errore interno: la sequenza non contiene tutto l'intervallo.")

    vincitore, _, posizione = trova_prima_fila_bingo(sequenza, minimo, massimo)
    if vincitore != fila_obiettivo or posizione != posizione_vittoria:
        raise RuntimeError("Errore interno: la sequenza non rispetta la fila obiettivo.")

    return sequenza, fila_obiettivo, None


def invia_messaggio_discord(contenuto: str):
    """Invia avvisi e risultati nel canale collegato al webhook Discord."""
    if not DISCORD_WEBHOOK_URL:
        raise RuntimeError("DISCORD_WEBHOOK_URL non configurato su Render.")

    payload = json.dumps({"content": contenuto}, ensure_ascii=False).encode("utf-8")
    req = Request(
        DISCORD_WEBHOOK_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=12) as response:
            if response.status not in (200, 204):
                raise RuntimeError(f"Webhook Discord: risposta HTTP {response.status}.")
    except HTTPError as exc:
        raise RuntimeError(f"Webhook Discord: HTTP {exc.code}.") from exc
    except URLError as exc:
        raise RuntimeError(f"Webhook Discord non raggiungibile: {exc.reason}") from exc


def richiesta_autorizzata():
    if not BOT_API_TOKEN:
        return False
    authorization = request.headers.get("Authorization", "")
    expected = f"Bearer {BOT_API_TOKEN}"
    return hmac.compare_digest(authorization, expected)


def errore_api(messaggio: str, codice: int):
    return jsonify({"error": messaggio}), codice


@app.route("/")
def home():
    return "Bingo Bot è ONLINE!"


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "online", "discord_connected": client.is_ready()})


@app.route("/api/new-game", methods=["POST"])
def nuova_partita():
    if not richiesta_autorizzata():
        return errore_api("Richiesta non autorizzata o BOT_API_TOKEN non configurato.", 401)

    dati = request.get_json(silent=True) or {}
    try:
        minimo = int(dati.get("min"))
        massimo = int(dati.get("max"))
    except (TypeError, ValueError):
        return errore_api("Intervallo minimo/massimo non valido.", 400)

    if minimo < 1 or massimo > 1000 or minimo >= massimo:
        return errore_api("Intervallo non valido: usa valori da 1 a 1000 e minimo inferiore al massimo.", 400)

    with state_lock:
        fila_obiettivo = stato_bot.get("fila_prossima")

    try:
        sequenza, fila_programmata, avviso_fallback = prepara_sequenza(
            minimo, massimo, fila_obiettivo
        )
    except RuntimeError as exc:
        messaggio = str(exc)
        try:
            invia_messaggio_discord(f"⚠️ **Errore nella preparazione della partita**\n{messaggio}")
        except Exception as notify_error:
            print(f"Impossibile inviare avviso Discord: {notify_error}")
        return errore_api(messaggio, 500)

    game_id = str(uuid.uuid4())
    numero_file = conteggio_file(minimo, massimo)
    ora = datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M:%S UTC")

    fila_prevista, ultimo_previsto, posizione_prevista = trova_prima_fila_bingo(
        sequenza, minimo, massimo
    )
    if avviso_fallback is not None:
        avviso = (
            f"⚠️ **FILA PROGRAMMATA NON VALIDA — PARTITA CASUALE**\n"
            f"{avviso_fallback}\n"
            f"Fila risultata vincente dalla sequenza casuale: **{fila_prevista}**, al "
            f"`{posizione_prevista}°` numero (numero `{ultimo_previsto}`).\n"
            f"Ora: `{ora}` · ID: `{game_id}`"
        )
    elif fila_programmata is None:
        avviso = (
            f"🎱 **NUOVA PARTITA CASUALE**\n"
            f"Intervallo: `{minimo}-{massimo}` · File disponibili: `{numero_file}`\n"
            f"Fila prevista dalla sequenza: **{fila_prevista}**, al "
            f"`{posizione_prevista}°` numero (numero `{ultimo_previsto}`).\n"
            f"Ora: `{ora}` · ID: `{game_id}`"
        )
    else:
        avviso = (
            f"⚠️ **PARTITA PROGRAMMATA — NON CASUALE** ⚠️\n"
            f"Fila obiettivo: **{fila_programmata}** su **{numero_file}** file.\n"
            f"Intervallo: `{minimo}-{massimo}` · Ora: `{ora}`\n"
            f"La sequenza è stata predisposta per completare la fila indicata. "
            f"Questa partita non è casuale: informare i partecipanti prima di iniziare.\n"
            f"Completamento previsto al `{posizione_prevista}°` numero "
            f"(numero `{ultimo_previsto}`). ID: `{game_id}`"
        )

    try:
        # In modalità programmata l'avviso esplicito deve essere pubblicato prima
        # che l'app riceva la sequenza e possa iniziare l'estrazione.
        invia_messaggio_discord(avviso)
    except Exception as exc:
        print(f"Errore invio avviso nuova partita: {exc}")
        return errore_api(
            "Non riesco ad avvisare il canale Discord. Partita non avviata: "
            "controlla DISCORD_WEBHOOK_URL su Render.",
            503,
        )

    if fila_obiettivo is not None:
        # La scelta vale per una sola partita. Anche una fila fuori intervallo
        # viene consumata: la partita parte casualmente e la richiesta non resta
        # attiva per una partita successiva per errore.
        with state_lock:
            if stato_bot.get("fila_prossima") == fila_obiettivo:
                stato_bot["fila_prossima"] = None
                salva_stato()

    return jsonify({
        "game_id": game_id,
        "sequence": sequenza,
        "rows": numero_file,
        "target_row": fila_programmata,
        "mode": "programmata" if fila_programmata is not None else "casuale",
    })


@app.route("/api/game-finished", methods=["POST"])
def partita_terminata():
    if not richiesta_autorizzata():
        return errore_api("Richiesta non autorizzata o BOT_API_TOKEN non configurato.", 401)

    dati = request.get_json(silent=True) or {}
    game_id = str(dati.get("game_id", "")).strip()
    try:
        minimo = int(dati.get("min"))
        massimo = int(dati.get("max"))
        estratti = [int(numero) for numero in dati.get("extracted", [])]
    except (TypeError, ValueError):
        return errore_api("Dati della partita non validi.", 400)

    if not game_id or minimo < 1 or massimo > 1000 or minimo >= massimo:
        return errore_api("Identificativo o intervallo della partita non valido.", 400)
    if len(estratti) != len(set(estratti)):
        return errore_api("La lista dei numeri estratti contiene duplicati.", 400)
    if any(numero < minimo or numero > massimo for numero in estratti):
        return errore_api("La lista contiene numeri fuori dall'intervallo della partita.", 400)

    with stats_lock:
        stats = carica_statistiche()
        if game_id in stats.get("game_ids", []):
            return jsonify({"status": "already_recorded"})

        fila, ultimo_numero, posizione = trova_prima_fila_bingo(
            estratti, minimo, massimo
        )
        stats["totale_partite"] = int(stats.get("totale_partite", 0)) + 1

        if fila is None:
            stats["partite_senza_bingo"] = int(stats.get("partite_senza_bingo", 0)) + 1
        else:
            chiave_fila = str(fila)
            stats.setdefault("vittorie_file", {})
            stats["vittorie_file"][chiave_fila] = (
                int(stats["vittorie_file"].get(chiave_fila, 0)) + 1
            )
            stats.setdefault("posizioni", []).append(posizione)

        stats.setdefault("game_ids", []).append(game_id)
        # Evita che il file cresca senza limite, conservando gli ultimi ID.
        stats["game_ids"] = stats["game_ids"][-10000:]
        salva_statistiche(stats)

    if fila is None:
        messaggio = (
            f"🏁 **PARTITA TERMINATA**\n"
            f"Nessuna fila completa. Numeri estratti: `{len(estratti)}`."
        )
        risultato = {"winner_row": None, "position": None, "last_number": None}
    else:
        messaggio = (
            f"🏆 **PARTITA TERMINATA — BINGO** 🏆\n"
            f"Prima fila completata: **{fila}**.\n"
            f"Completata al **{posizione}° numero estratto**, con il numero **{ultimo_numero}**."
        )
        risultato = {
            "winner_row": fila,
            "position": posizione,
            "last_number": ultimo_numero,
        }

    try:
        invia_messaggio_discord(messaggio)
    except Exception as exc:
        # Le statistiche sono già state salvate: un problema del webhook non
        # deve provocare una seconda registrazione della stessa partita.
        print(f"Errore invio risultato partita su Discord: {exc}")

    return jsonify({"status": "recorded", **risultato})


def genera_grafico_vittorie(stats):
    vittorie_map = stats.get("vittorie_file", {})
    numeri_file_registrati = [int(key) for key in vittorie_map.keys()]
    ultimo_indice = max([20, *numeri_file_registrati])
    file_ids = list(range(1, ultimo_indice + 1))
    vittorie = [vittorie_map.get(str(i), 0) for i in file_ids]

    altezza = min(14, max(5, len(file_ids) * 0.28))
    larghezza = min(28, max(10, len(file_ids) * 0.45))
    fig, ax = plt.subplots(figsize=(larghezza, altezza))
    bars = ax.bar(
        [f"Fila {i}" for i in file_ids],
        vittorie,
        color="#5865F2",
        edgecolor="#4752C4",
    )
    ax.set_title(
        "Frequenza Vittorie per Fila nel Bingo",
        fontsize=14,
        fontweight="bold",
        pad=15,
    )
    ax.set_ylabel("Numero di Vittorie", fontsize=11)
    ax.set_xlabel("File", fontsize=11)
    plt.xticks(rotation=45, ha="right")

    for bar in bars:
        yval = bar.get_height()
        if yval > 0:
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                yval + 0.1,
                int(yval),
                ha="center",
                va="bottom",
                fontsize=9,
            )

    plt.tight_layout()
    buffer = __import__("io").BytesIO()
    plt.savefig(buffer, format="png", dpi=150)
    buffer.seek(0)
    plt.close(fig)
    return buffer


@client.event
async def on_ready():
    print(f"Bot connesso con successo come: {client.user}")


@client.event
async def on_message(message):
    if message.author == client.user or message.webhook_id is not None:
        return

    contenuto = message.content.strip()
    minuscolo = contenuto.lower()

    if minuscolo == "!fila" or minuscolo.startswith("!fila "):
        permessi_guild = getattr(message.author, "guild_permissions", None)
        autorizzato = (
            bool(permessi_guild and permessi_guild.administrator)
            or message.author.id in {
                int(value.strip())
                for value in os.getenv("ADMIN_USER_IDS", "").split(",")
                if value.strip().isdigit()
            }
        )
        if not autorizzato:
            await message.channel.send("⛔ Non hai i permessi per impostare la fila.")
            return

        parti = contenuto.split(maxsplit=1)
        if len(parti) == 1:
            with state_lock:
                fila_attuale = stato_bot.get("fila_prossima")
            if fila_attuale is None:
                await message.channel.send(
                    "Nessuna fila programmata. Usa `!fila NUMERO` oppure `!fila off`."
                )
            else:
                await message.channel.send(
                    f"La prossima partita è programmata per la **fila {fila_attuale}**. "
                    "La modalità programmata verrà dichiarata nel canale quando inizierà la partita."
                )
            return

        valore = parti[1].strip().lower()
        if valore in {"off", "reset", "casuale"}:
            with state_lock:
                stato_bot["fila_prossima"] = None
                salva_stato()
            await message.channel.send(
                "✅ Programmazione rimossa. La prossima partita userà una sequenza casuale."
            )
            return

        try:
            fila = int(valore)
            if fila < 1:
                raise ValueError
        except ValueError:
            await message.channel.send("Uso corretto: `!fila 7` oppure `!fila off`.")
            return

        with state_lock:
            stato_bot["fila_prossima"] = fila
            salva_stato()
        await message.channel.send(
            f"⚠️ **Fila {fila} impostata per la prossima partita.**\n"
            "Quando l'app avvia la partita, la fila viene verificata rispetto al range scelto. "
            "Se non è valida, la partita parte comunque con una sequenza casuale."
        )
        return

    if minuscolo == "!stats":
        stats = carica_statistiche()
        totale = int(stats.get("totale_partite", 0))
        vittorie_map = stats.get("vittorie_file", {})
        posizioni = stats.get("posizioni", [])

        if totale == 0:
            await message.channel.send("📊 Non ci sono ancora partite registrate.")
            return

        if vittorie_map:
            top_fila = max(vittorie_map, key=lambda key: int(vittorie_map[key]))
            top_vittorie = int(vittorie_map.get(top_fila, 0))
            testo_top = f"**Fila più vincente:** fila {top_fila} ({top_vittorie} vittorie)\n"
        else:
            testo_top = "**Fila più vincente:** nessuna vittoria registrata\n"

        media_posizione = (
            f"{sum(posizioni) / len(posizioni):.1f}° numero"
            if posizioni
            else "non disponibile"
        )
        testo = (
            "📊 **STATISTICHE GENERALI BINGO** 📊\n"
            f"• **Partite registrate:** `{totale}`\n"
            f"• **Partite senza fila completa:** `{stats.get('partite_senza_bingo', 0)}`\n"
            f"• {testo_top}"
            f"• **Media estrazioni per fare Bingo:** `{media_posizione}`"
        )

        buffer = genera_grafico_vittorie(stats)
        file_grafico = discord.File(buffer, filename="statistiche_bingo.png")
        await message.channel.send(content=testo, file=file_grafico)
        return

    if minuscolo in {"!help", "!comandi"}:
        await message.channel.send(
            "**Comandi Bingo**\n"
            "`!fila NUMERO` — programma la fila della prossima partita (solo amministratori).\n"
            "`!fila off` — rimuove la programmazione.\n"
            "`!fila` — mostra la fila programmata.\n"
            "`!stats` — mostra le statistiche registrate."
        )


def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


if __name__ == "__main__":
    Thread(target=run_web_server, daemon=True).start()

    if not DISCORD_TOKEN:
        print("ERRORE: la variabile DISCORD_TOKEN non è stata trovata su Render!")
    elif not BOT_API_TOKEN:
        print("ATTENZIONE: BOT_API_TOKEN mancante; le API delle partite rifiuteranno le richieste.")
    elif not DISCORD_WEBHOOK_URL:
        print("ATTENZIONE: DISCORD_WEBHOOK_URL mancante; non sarà possibile pubblicare gli avvisi.")

    if DISCORD_TOKEN:
        client.run(DISCORD_TOKEN)
