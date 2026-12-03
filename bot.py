
import sys
import glob
import importlib
from pathlib import Path
from pyrogram import Client, idle, __version__
from pyrogram.raw.all import layer
import time
from pyrogram.errors import FloodWait
import asyncio
from datetime import date, datetime
import pytz
from aiohttp import web
from database.ia_filterdb import MEDIA_MODELS, instances
from database.users_chats_db import db
from info import *
from utils import temp
from Script import script
from plugins import web_server, check_expired_premium, keep_alive
from dreamxbotz.Bot import dreamxbotz
from dreamxbotz.util.keepalive import ping_server
from dreamxbotz.Bot.clients import initialize_clients
from PIL import Image

Image.MAX_IMAGE_PIXELS = 500_000_000

import logging
import logging.config

logging.config.fileConfig('logging.conf')
logging.getLogger().setLevel(logging.INFO)
logging.getLogger("pyrogram").setLevel(logging.WARNING)  # FloodWait/connect issues now visible in logs
logging.getLogger("imdbpy").setLevel(logging.ERROR)
logging.getLogger("aiohttp").setLevel(logging.ERROR)
logging.getLogger("aiohttp.web").setLevel(logging.ERROR)
logging.getLogger("pymongo").setLevel(logging.WARNING)

botStartTime = time.time()
ppath = "plugins/*.py"
files = glob.glob(ppath)


web_runner = None


async def start_web_server():
    """Open the HTTP port first so Render's port scan passes even if
    Telegram / Mongo startup is slow."""
    global web_runner
    if web_runner is not None:
        return
    web_runner = web.AppRunner(await web_server())
    await web_runner.setup()
    await web.TCPSite(web_runner, "0.0.0.0", PORT).start()
    logging.info(f"Web server listening on 0.0.0.0:{PORT}")


async def dreamxbotz_start():
    await start_web_server()
    logging.info('Initalizing DreamxBotz')

    logging.info('Connecting to Telegram...')
    await dreamxbotz.start()
    logging.info('Telegram connected')
    bot_info = await dreamxbotz.get_me()
    dreamxbotz.username = bot_info.username

    await initialize_clients()

    for name in files:
        with open(name) as a:
            patt = Path(a.name)
            plugin_name = patt.stem.replace(".py", "")
            plugins_dir = Path(f"plugins/{plugin_name}.py")
            import_path = "plugins.{}".format(plugin_name)
            spec = importlib.util.spec_from_file_location(
                import_path, plugins_dir
            )
            load = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(load)
            sys.modules["plugins." + plugin_name] = load
            print("DreamxBotz Imported => " + plugin_name)

    if ON_HEROKU:
        asyncio.create_task(ping_server())

    b_users, b_chats = await db.get_banned()
    temp.BANNED_USERS = b_users
    temp.BANNED_CHATS = b_chats

    # Initialize indexes on each Umongo Instance. The registered model
    # classes are not the objects that own ensure_indexes().
    for index, instance in enumerate(instances, start=1):
        try:
            await asyncio.wait_for(instance.ensure_indexes(), timeout=30)
            logging.info("Database %s indexes initialized.", index)
        except Exception as e:
            # Keep startup alive, but retain the full traceback in Render logs.
            logging.exception(
                "Database %s index initialization failed: %s", index, e
            )

    print(f"{len(MEDIA_MODELS)} Database(s) Initialized.")

    me = await dreamxbotz.get_me()
    temp.ME = me.id
    temp.U_NAME = me.username
    temp.B_NAME = me.first_name
    temp.B_LINK = me.mention

    dreamxbotz.username = '@' + me.username

    dreamxbotz.loop.create_task(
        check_expired_premium(dreamxbotz)
    )

    logging.info(
        f"{me.first_name} with Pyrogram v{__version__} "
        f"(Layer {layer}) started on {me.username}."
    )
    logging.info(LOG_STR)
    logging.info(script.LOGO)

    tz = pytz.timezone('Asia/Kolkata')
    today = date.today()
    now = datetime.now(tz)
    time = now.strftime("%H:%M:%S %p")

    await dreamxbotz.send_message(
        chat_id=LOG_CHANNEL,
        text=script.RESTART_TXT.format(temp.B_LINK, today, time)
    )

    dreamxbotz.loop.create_task(keep_alive())

    await idle()


if __name__ == '__main__':
    loop = asyncio.get_event_loop()

    while True:
        try:
            loop.run_until_complete(dreamxbotz_start())
            break

        except FloodWait as e:
            print(f"FloodWait! Sleeping for {e.value} seconds.")
            time.sleep(e.value)

        except KeyboardInterrupt:
            logging.info('Service Stopped Bye 👋')
            break

