
import json
import os
from datetime import datetime, timezone
from threading import Thread

import discord
from discord.ext import commands
from flask import Flask


# ==================================================
# SERVER WEB PER RENDER
# ==================================================

app = Flask("")


@app.route("/")
def home():
    return "Call of War Bot è ONLINE!"


def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False
    )


Thread(target=run_web_server, daemon=True).start()


# ==================================================
# CONFIGURAZIONE
# ==================================================

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

CHANNEL_NAME = "nuove-partite-aperte"
DATABASE_FILE = "partite_pubblicate.json"


# ==================================================
# DISCORD BOT
# ==================================================

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents
)


# ==================================================
# GESTIONE DATABASE
# ==================================================

def carica_partite_pubblicate():
    """Carica gli ID delle partite già pubblicate."""

    if not os.path.exists(DATABASE_FILE):
        return {}

    try:
        with open(DATABASE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)

            return data if isinstance(data, dict) else {}

    except Exception as e:
        print(f"Errore caricamento database: {e}")
        return {}


def salva_partite_pubblicate(data):
    """Salva gli ID delle partite pubblicate."""

    try:
        with open(DATABASE_FILE, "w", encoding="utf-8") as file:
            json.dump(
                data,
                file,
                indent=4,
                ensure_ascii=False
            )

    except Exception as e:
        print(f"Errore salvataggio database: {e}")


# ==================================================
# CREAZIONE CANALE DISCORD
# ==================================================

async def ottieni_o_crea_canale(guild):

    channel = discord.utils.get(
        guild.text_channels,
        name=CHANNEL_NAME
    )

    if channel:
        return channel, False

    channel = await guild.create_text_channel(
        CHANNEL_NAME,
        topic="Notifiche automatiche delle nuove partite di Call of War."
    )

    await channel.send(
        "🌍 **CALL OF WAR | MONITORAGGIO PARTITE**\n\n"
        "Questo canale è dedicato alle nuove partite disponibili "
        "nella versione italiana di Call of War.\n\n"
        "Qui verranno pubblicate le nuove partite individuate dal bot."
    )

    print(
        f"Creato il canale #{CHANNEL_NAME} "
        f"nel server {guild.name}"
    )

    return channel, True


# ==================================================
# CREAZIONE MESSAGGIO PARTITA
# ==================================================

def crea_embed_partita(partita, test=False):

    embed = discord.Embed(
        title=(
            "🧪 TEST - Nuova partita disponibile"
            if test
            else "🆕 Nuova partita disponibile!"
        ),
        description=partita.get(
            "scenario",
            "Nuova partita Call of War"
        ),
        color=discord.Color.blurple(),
        timestamp=datetime.now(timezone.utc)
    )

    embed.add_field(
        name="🆔 ID partita",
        value=f"`{partita.get('id', 'N/D')}`",
        inline=True
    )

    if partita.get("giocatori"):
        embed.add_field(
            name="👥 Giocatori",
            value=str(partita["giocatori"]),
            inline=True
        )

    if partita.get("posti_liberi"):
        embed.add_field(
            name="📌 Posti liberi",
            value=str(partita["posti_liberi"]),
            inline=True
        )

    if partita.get("velocita"):
        embed.add_field(
            name="⚡ Velocità",
            value=str(partita["velocita"]),
            inline=True
        )

    embed.add_field(
        name="🔎 Come partecipare",
        value=(
            "Apri Call of War → Giochi → Nuovi giochi\n"
            "Cerca la partita utilizzando il suo ID."
        ),
        inline=False
    )

    embed.set_footer(
        text="Call of War • Versione italiana"
    )

    return embed


# ==================================================
# PUBBLICAZIONE NUOVA PARTITA
# ==================================================

async def pubblica_nuova_partita(guild, partita):
    """
    Pubblica una nuova partita.
    Non pubblica nuovamente un ID già registrato
    per lo stesso server Discord.
    """

    game_id = str(partita.get("id", "")).strip()

    if not game_id:
        print("Errore: ID partita mancante.")
        return False

    database = carica_partite_pubblicate()

    guild_id = str(guild.id)

    ids_pubblicati = database.get(guild_id, [])

    if not isinstance(ids_pubblicati, list):
        ids_pubblicati = []

    if game_id in ids_pubblicati:
        print(f"Partita {game_id} già pubblicata.")
        return False

    channel, _ = await ottieni_o_crea_canale(guild)

    embed = crea_embed_partita(partita)

    await channel.send(embed=embed)

    ids_pubblicati.append(game_id)

    database[guild_id] = ids_pubblicati

    salva_partite_pubblicate(database)

    print(f"Nuova partita pubblicata: {game_id}")

    return True


# ==================================================
# EVENTI DISCORD
# ==================================================

@bot.event
async def on_ready():

    print("=" * 45)
    print("CALL OF WAR BOT")
    print(f"Connesso come: {bot.user}")
    print(f"Server collegati: {len(bot.guilds)}")
    print("=" * 45)

    for guild in bot.guilds:

        try:
            await ottieni_o_crea_canale(guild)

        except discord.Forbidden:
            print(
                f"Permessi insufficienti nel server {guild.name}"
            )

        except Exception as e:
            print(f"Errore inizializzazione server: {e}")


@bot.event
async def on_guild_join(guild):

    try:
        await ottieni_o_crea_canale(guild)

    except Exception as e:
        print(f"Errore creazione canale: {e}")


# ==================================================
# COMANDO DI TEST
# ==================================================

@bot.command(name="testpartita")
@commands.guild_only()
@commands.has_permissions(manage_channels=True)
async def test_partita(ctx):

    channel, _ = await ottieni_o_crea_canale(ctx.guild)

    partita_test = {
        "id": "1234567",
        "scenario": "Mondo in guerra",
        "giocatori": "12/100",
        "posti_liberi": "88",
        "velocita": "4x"
    }

    embed = crea_embed_partita(
        partita_test,
        test=True
    )

    await channel.send(embed=embed)

    await ctx.reply(
        "✅ Messaggio di test inviato nel canale delle nuove partite.",
        mention_author=False
    )


@bot.event
async def on_command_error(ctx, error):

    if isinstance(error, commands.MissingPermissions):
        await ctx.send(
            "❌ Non hai i permessi per utilizzare questo comando."
        )

    elif isinstance(error, commands.NoPrivateMessage):
        return

    elif not isinstance(error, commands.CommandNotFound):
        print(f"Errore comando: {error}")


# ==================================================
# AVVIO
# ==================================================

if __name__ == "__main__":

    if DISCORD_TOKEN:
        bot.run(DISCORD_TOKEN)

    else:
        print(
            "ERRORE: Variabile DISCORD_TOKEN non trovata!"
        )
