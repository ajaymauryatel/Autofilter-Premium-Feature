import re
import logging
from pyrogram import Client, filters
from info import DELETE_CHANNELS
from database.ia_filterdb import MEDIA_MODELS, unpack_new_file_id

logger = logging.getLogger(__name__)

media_filter = filters.document | filters.video | filters.audio


@Client.on_message(filters.chat(DELETE_CHANNELS) & media_filter)
async def deletemultiplemedia(bot, message):
    """Delete media files from all six databases."""

    for file_type in ("document", "video", "audio"):
        media = getattr(message, file_type, None)
        if media is not None:
            break
    else:
        return

    try:
        file_id, file_ref = unpack_new_file_id(media.file_id)
        deleted = 0

        # First, delete by file ID from all databases.
        for model in MEDIA_MODELS:
            result = await model.collection.delete_one({
                "_id": file_id
            })
            deleted += result.deleted_count

        # If not found, try normalized filename.
        if not deleted:
            file_name = re.sub(
                r"(_|\-|\.|\+)",
                " ",
                str(media.file_name)
            )

            for model in MEDIA_MODELS:
                result = await model.collection.delete_many({
                    "file_name": file_name,
                    "file_size": media.file_size,
                    "mime_type": media.mime_type
                })
                deleted += result.deleted_count

        # Final fallback: original filename.
        if not deleted:
            for model in MEDIA_MODELS:
                result = await model.collection.delete_many({
                    "file_name": media.file_name,
                    "file_size": media.file_size,
                    "mime_type": media.mime_type
                })
                deleted += result.deleted_count

        if deleted:
            logger.info(
                "File successfully deleted from database. Deleted: %s",
                deleted
            )
        else:
            logger.info("File not found in any database.")

    except Exception:
        logger.exception("Error deleting media from databases.")
