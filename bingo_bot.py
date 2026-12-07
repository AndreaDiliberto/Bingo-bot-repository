
    
  
                except (discord.Forbidden, discord.HTTPException):
                    # Non segno l'ID come visto: al prossimo giro il bot riproverà.
                    logger.exception("Invio della partita %s non riuscito.", partita["id"])
                    continue
            else:
                logger.info(
                    "Nuova partita %s rilevata ma senza posti liberi: nessuna notifica.",
                    partita["id"],
                )

            seen_ids.add(partita["id"])
            changed = True

        record["seen_ids"] = sorted(seen_ids)
        record["last_scan_at"] = datetime.now(timezone.utc).isoformat()

    if changed:
        salva_database(database)
    elif database.get("guilds"):
        # Salva anche l'orario dell'ultima scansione, se il JSON è cambiato.
        salva_database(database)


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
    database = carica_database()
    record = database.get("guilds", {}).get(str(ctx.guild.id), {})
    count = len(record.get("seen_ids", [])) if isinstance(record, dict) else 0
    status_text = "attivo" if controlla_nuove_partite.is_running() else "non attivo"

    await ctx.reply(
        f"🤖 Monitor: **{status_text}**\n"
        f"⏱️ Intervallo: **{POLL_INTERVAL // 60} minuti**\n"
        f"🇮🇹 ID italiani già registrati: **{count}**\n"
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


