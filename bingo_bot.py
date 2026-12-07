import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from threading import Thread
from urllib.parse import urlparse

import discord
import requests
from bs4 import BeautifulSoup
from discord.ext import commands, tasks
from flask import Flask


# ============================================================
# WEB SERVER (per mantenere il servizio raggiungibile su Render)
# ============================================================

app = Flask("call_of_war_bot")


@app.route("/")
def home():
    return "Call of War Bot è ONLINE!"


def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


Thread(target=run_web_server, daemon=True).start()


# ============================================================
# CONFIGURAZIONE
# ============================================================

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_NAME = os.getenv("DISCORD_CHANNEL_NAME", "nuove-partite-aperte")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL_SECONDS", "180"))
SOURCE_URL = "https://kr-cowstats.com/games_list"
SOURCE_GAME_URL = "https://kr-cowstats.com/{game_id}"
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_TABLE = "guild_monitor_state"
REQUEST_TIMEOUT = 25

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("call-of-war-bot")


# ============================================================
# DISCORD
# ============================================================

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


# ============================================================
# DATABASE SUPABASE: ID GIA' VISTI PER SERVER DISCORD
# ============================================================

class DatabaseError(Exception):
    """Errore durante la lettura o scrittura dello stato su Supabase."""


def supabase_headers(prefer=None):
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise DatabaseError(
            "Configurazione Supabase mancante: imposta SUPABASE_URL e "
            "SUPABASE_SERVICE_ROLE_KEY nelle variabili Render."
        )

    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    return headers


def carica_stato_guild(guild_id):
    """Restituisce lo stato del server Discord, oppure None se è la prima scansione."""
    url = f"{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}"
    params = {
        "select": "guild_id,initialized,seen_ids,initialized_at,last_scan_at",
        "guild_id": f"eq.{guild_id}",
        "limit": "1",
    }

    try:
        response = requests.get(
            url,
            headers=supabase_headers(),
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        rows = response.json()
        return rows[0] if rows else None
    except (requests.RequestException, ValueError) as error:
        raise DatabaseError(f"Lettura Supabase non riuscita: {error}") from error


def salva_stato_guild(guild_id, record):
    """Inserisce o aggiorna lo stato di un server Discord su Supabase."""
    url = f"{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}"
    payload = {
        "guild_id": str(guild_id),
        "initialized": bool(record.get("initialized", False)),
        "seen_ids": sorted({str(value) for value in record.get("seen_ids", [])}),
        "initialized_at": record.get("initialized_at"),
        "last_scan_at": record.get("last_scan_at"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        response = requests.post(
            url,
            headers=supabase_headers("resolution=merge-duplicates,return=minimal"),
            params={"on_conflict": "guild_id"},
            json=payload,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        raise DatabaseError(f"Salvataggio Supabase non riuscito: {error}") from error


# ============================================================
# LETTURA DEL PORTALE COW STATS
# ============================================================

class SourceError(Exception):
    """Errore di rete o di formato nella sorgente CoW Stats."""


def testo_cella(cella):
    return " ".join(cella.stripped_strings).strip()


def indice_colonna(headers, parole, default=None):
    for index, header in enumerate(headers):
        normalized = header.casefold()
        if all(word.casefold() in normalized for word in parole):
            return index
    return default


def estrai_game_id(row):
    for link in row.find_all("a", href=True):
        href = link.get("href", "")
        path = urlparse(href).path.rstrip("/")
        candidate = path.split("/")[-1]

        if re.fullmatch(r"1\d{7}", candidate):
            return candidate

        visible_text = link.get_text(" ", strip=True)
        if re.fullmatch(r"1\d{7}", visible_text):
            return visible_text

    return None


def numero_intero(value):
    match = re.search(r"-?\d+", value or "")
    if not match:
        return None
    try:
        return int(match.group(0))
    except ValueError:
        return None


def numero_decimale(value):
    match = re.search(r"-?\d+(?:[.,]\d+)?", value or "")
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", "."))
    except ValueError:
        return None


def server_italiano(value):
    normalized = (value or "").strip().upper()
    return normalized.startswith("IT") or "🇮🇹" in normalized or "ITALIAN" in normalized


def recupera_partite_italiane():
    """Legge l'elenco pubblico del portale e restituisce le partite IT🇮🇹.

    La funzione non interagisce con il client di gioco: legge solo la pagina
    pubblica di CoW Stats Portal.
    """

    headers = {
        "User-Agent": "CallOfWarFriendsDiscordBot/1.0 (public game-list monitor)",
        "Accept": "text/html,application/xhtml+xml",
    }

    try:
        response = requests.get(
            SOURCE_URL,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        raise SourceError(f"Errore HTTP durante il contatto con CoW Stats: {error}") from error

    soup = BeautifulSoup(response.text, "html.parser")
    candidate_tables = []

    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if any(estrai_game_id(row) for row in rows):
            candidate_tables.append(table)

    if not candidate_tables:
        raise SourceError(
            "Non trovo la tabella delle partite: il portale potrebbe aver cambiato struttura."
        )

    table = candidate_tables[0]
    header_row = table.find("tr")
    header_cells = header_row.find_all(["th", "td"], recursive=False) if header_row else []
    column_headers = [testo_cella(cell).casefold() for cell in header_cells]

    server_idx = indice_colonna(column_headers, ["server"], default=2)
    scenario_idx = indice_colonna(column_headers, ["scenario"], default=server_idx + 1)
    day_idx = indice_colonna(column_headers, ["game", "day"], default=server_idx + 2)
    start_idx = indice_colonna(column_headers, ["start", "date"], default=server_idx + 3)
    slots_idx = indice_colonna(column_headers, ["open", "slot"], default=server_idx + 4)
    power_idx = indice_colonna(column_headers, ["average", "power"], default=server_idx + 5)

    games = []
    total_game_rows = 0

    for row in table.find_all("tr"):
        game_id = estrai_game_id(row)
        if not game_id:
            continue

        total_game_rows += 1
        cells = row.find_all("td", recursive=False)
        if not cells:
            cells = row.find_all("td")

        values = [testo_cella(cell) for cell in cells]

        if server_idx >= len(values):
            continue

        server = values[server_idx]
        if not server_italiano(server):
            continue

        def value_at(index):
            return values[index] if index is not None and 0 <= index < len(values) else ""

        scenario = value_at(scenario_idx) or "Scenario non indicato"
        game_day = numero_intero(value_at(day_idx))
        open_slots = numero_intero(value_at(slots_idx))
        average_power = numero_decimale(value_at(power_idx))
        start_date = value_at(start_idx) or "Non disponibile"

        if open_slots is None:
            logger.warning("Posti liberi non leggibili per la partita %s: %r", game_id, value_at(slots_idx))
            continue

        games.append({
            "id": game_id,
            "server": server,
            "scenario": scenario,
            "game_day": game_day,
            "start_date": start_date,
            "open_slots": open_slots,
            "average_power": average_power,
            "url": SOURCE_GAME_URL.format(game_id=game_id),
        })

    if total_game_rows == 0:
        raise SourceError("La tabella è stata trovata, ma non contiene partite: evito di aggiornare il database.")

    logger.info(
        "CoW Stats: lette %s partite, di cui %s sul server italiano.",
        total_game_rows,
        len(games),
    )

    return games


# ============================================================
# CANALE DISCORD E MESSAGGI
# ============================================================

async def ottieni_o_crea_canale(guild):
    channel = discord.utils.get(guild.text_channels, name=CHANNEL_NAME)

    if channel:
        return channel

    channel = await guild.create_text_channel(
        CHANNEL_NAME,
        topic="Notifiche automatiche delle nuove partite di Call of War sul server italiano.",
    )

    await channel.send(
        "🌍 **CALL OF WAR | MONITORAGGIO PARTITE**\n\n"
        "Questo canale pubblica le nuove partite italiane rilevate da CoW Stats Portal.\n"
        f"Controllo automatico ogni {POLL_INTERVAL // 60} minuti circa.\n\n"
        "La prima scansione registra le partite già presenti, senza pubblicarle tutte. "
        "Le notifiche partiranno dalle nuove partite rilevate successivamente."
    )

    logger.info("Creato il canale #%s nel server %s.", CHANNEL_NAME, guild.name)
    return channel


def crea_embed_partita(partita, test=False):
    game_id = partita["id"]
    title = "🧪 TEST - Nuova partita italiana" if test else "🇮🇹 Nuova partita italiana disponibile!"

    embed = discord.Embed(
        title=title,
        url=partita.get("url", SOURCE_GAME_URL.format(game_id=game_id)),
        description=f"**{partita.get('scenario', 'Scenario non indicato')}**",
        color=discord.Color.blurple(),
        timestamp=datetime.now(timezone.utc),
    )

    embed.add_field(name="🆔 ID partita", value=f"`{game_id}`", inline=True)
    embed.add_field(name="🗺️ Giorno di gioco", value=str(partita.get("game_day") or "N/D"), inline=True)
    embed.add_field(name="👥 Posti liberi", value=f"**{partita.get('open_slots', 'N/D')}**", inline=True)
    embed.add_field(name="🚀 Inizio partita", value=str(partita.get("start_date", "N/D")), inline=False)

    if partita.get("average_power") is not None:
        embed.add_field(
            name="📊 Potenza media",
            value=str(partita["average_power"]),
            inline=True,
        )

    embed.add_field(
        name="🔗 Apri scheda partita",
        value=f"[Visualizza partita {game_id}]({partita.get('url', SOURCE_GAME_URL.format(game_id=game_id))})",
        inline=False,
    )
    embed.set_footer(text="Fonte: CoW Stats Portal • Server IT🇮🇹")

    return embed


# ============================================================
# MONITOR AUTOMATICO
# ============================================================

@tasks.loop(seconds=POLL_INTERVAL)
async def controlla_nuove_partite():
    try:
        # La richiesta HTTP viene eseguita fuori dall'event loop di Discord.
        partite = await asyncio.to_thread(recupera_partite_italiane)
    except SourceError as error:
        logger.error("Monitoraggio saltato: %s", error)
        return
    except Exception:
        logger.exception("Errore imprevisto durante la scansione delle partite.")
        return

    current_ids = {game["id"] for game in partite}

    for guild in bot.guilds:
        guild_id = str(guild.id)

        try:
            channel = await ottieni_o_crea_canale(guild)
        except (discord.Forbidden, discord.HTTPException):
            logger.exception(
                "Non riesco ad accedere/creare #%s nel server %s. Controlla i permessi del bot.",
                CHANNEL_NAME,
                guild.name,
            )
            continue

        try:
            record = await asyncio.to_thread(carica_stato_guild, guild_id)
        except DatabaseError:
            logger.exception("Impossibile leggere lo stato Supabase per %s: salto questa scansione.", guild.name)
            continue

        # Prima esecuzione: registra le partite correnti senza notifiche arretrate.
        if not isinstance(record, dict) or not record.get("initialized"):
            initial_record = {
                "initialized": True,
                "seen_ids": sorted(current_ids),
                "initialized_at": datetime.now(timezone.utc).isoformat(),
                "last_scan_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                await asyncio.to_thread(salva_stato_guild, guild_id, initial_record)
            except DatabaseError:
                logger.exception("Impossibile inizializzare lo stato Supabase per %s.", guild.name)
                continue

            logger.info(
                "Prima scansione per %s: registrati %s ID italiani, nessuna notifica arretrata.",
                guild.name,
                len(current_ids),
            )
            try:
                await channel.send(
                    "✅ **Monitor automatico attivo!**\n"
                    f"Ho registrato {len(current_ids)} partite italiane già presenti nel portale. "
                    "Da ora segnalerò qui le nuove partite con posti disponibili."
                )
            except discord.HTTPException:
                logger.exception("Non riesco a inviare il messaggio di attivazione in %s.", guild.name)
            continue

        seen_ids = set(str(game_id) for game_id in (record.get("seen_ids") or []))
        nuove_partite = [game for game in partite if game["id"] not in seen_ids]
        nuove_partite.sort(key=lambda game: int(game["id"]))

        for partita in nuove_partite:
            if partita["open_slots"] > 0:
                try:
                    await channel.send(embed=crea_embed_partita(partita))
                    logger.info(
                        "Pubblicata partita %s (%s posti liberi) in %s.",
                        partita["id"], partita["open_slots"], guild.name,
                    )
                except (discord.Forbidden, discord.HTTPException):
                    logger.exception("Invio della partita %s non riuscito.", partita["id"])
                    continue
            else:
                logger.info(
                    "Nuova partita %s rilevata ma senza posti liberi: nessuna notifica.",
                    partita["id"],
                )

            seen_ids.add(partita["id"])

        updated_record = {
            "initialized": True,
            "seen_ids": sorted(seen_ids),
            "initialized_at": record.get("initialized_at"),
            "last_scan_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            await asyncio.to_thread(salva_stato_guild, guild_id, updated_record)
        except DatabaseError:
            logger.exception("Impossibile salvare lo stato Supabase per %s.", guild.name)


@controlla_nuove_partite.before_loop
async def prima_della_scansione():
    await bot.wait_until_ready()


# ============================================================
# EVENTI DISCORD
# ============================================================

@bot.event
async def on_ready():
    logger.info("Connesso a Discord come %s.", bot.user)
    logger.info("Server collegati: %s", len(bot.guilds))

    for guild in bot.guilds:
        try:
            await ottieni_o_crea_canale(guild)
        except (discord.Forbidden, discord.HTTPException):
            logger.exception(
                "Impossibile preparare #%s in %s. Il bot deve poter vedere il server e creare canali.",
                CHANNEL_NAME,
                guild.name,
            )

    if not controlla_nuove_partite.is_running():
        controlla_nuove_partite.start()


@bot.event
async def on_guild_join(guild):
    try:
        await ottieni_o_crea_canale(guild)
    except Exception:
        logger.exception("Errore durante la creazione del canale nel server %s.", guild.name)


# ============================================================
# COMANDI
# ============================================================

@bot.command(name="testpartita")
@commands.guild_only()
@commands.cooldown(1, 30, commands.BucketType.guild)
async def test_partita(ctx):
    """Invia una notifica di prova. Non richiede permessi speciali all'utente."""

    try:
        channel = await ottieni_o_crea_canale(ctx.guild)
        partita_test = {
            "id": "12345678",
            "scenario": "Clash of Nations [x1]",
            "game_day": 1,
            "start_date": "07-12-2026 20:00:00 (esempio)",
            "open_slots": 22,
            "average_power": 0,
            "url": "https://kr-cowstats.com/games_list",
        }

        await channel.send(embed=crea_embed_partita(partita_test, test=True))
        await ctx.reply("✅ Messaggio di test inviato.", mention_author=False)

    except discord.Forbidden:
        await ctx.reply(
            "❌ Il bot non ha i permessi per scrivere nel canale. "
            "Concedigli **Visualizzare canali**, **Inviare messaggi** e **Incorpora link**.",
            mention_author=False,
        )
    except discord.HTTPException:
        logger.exception("Errore Discord durante il comando testpartita.")
        await ctx.reply("❌ Discord non ha accettato il messaggio di test.", mention_author=False)


@bot.command(name="stato")
@commands.guild_only()
async def stato(ctx):
    status_text = "attivo" if controlla_nuove_partite.is_running() else "non attivo"
    try:
        record = await asyncio.to_thread(carica_stato_guild, str(ctx.guild.id))
        count = len(record.get("seen_ids", [])) if record else 0
        database_status = "connesso" if record is not None else "in attesa della prima scansione"
    except DatabaseError:
        count = 0
        database_status = "errore di connessione"

    await ctx.reply(
        f"🤖 Monitor: **{status_text}**\n"
        f"⏱️ Intervallo: **{POLL_INTERVAL // 60} minuti**\n"
        f"🇮🇹 ID italiani già registrati: **{count}**\n"
        f"🗄️ Database Supabase: **{database_status}**\n"
        f"🔎 Fonte: [CoW Stats Portal]({SOURCE_URL})",
        mention_author=False,
    )


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.NoPrivateMessage):
        return
    if isinstance(error, commands.CommandOnCooldown):
        await ctx.reply(
            f"⏳ Riprova tra {error.retry_after:.0f} secondi.",
            mention_author=False,
        )
        return

    logger.error("Errore comando %s: %s", getattr(ctx.command, "name", "sconosciuto"), error)


# ============================================================
# AVVIO
# ============================================================

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        logger.error("Variabile DISCORD_TOKEN non trovata. Inseriscila nelle Environment Variables di Render.")
    else:
        bot.run(DISCORD_TOKEN)
