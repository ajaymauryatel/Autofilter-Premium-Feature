

import asyncio
import base64
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from struct import pack
from typing import Dict, List

from marshmallow import ValidationError
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError, PyMongoError
from pyrogram.file_id import FileId
from umongo import Document, Instance, fields

from info import *
from utils import get_settings, save_group_settings

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# --------------------------------------------------
# DATABASE CONNECTIONS (1 to 6, only the filled ones are used)
# --------------------------------------------------

DB_URIS = [
    DATABASE_URI,
    DATABASE_URI2,
    DATABASE_URI3,
    DATABASE_URI4,
    DATABASE_URI5,
    DATABASE_URI6
]

# Each DB is filled up to this size (MB). Default 512 MB = full Atlas free tier.
DB_LIMIT = DB_SIZE_LIMIT_MB if 'DB_SIZE_LIMIT_MB' in globals() else 512

# How long a DB size reading is trusted (seconds). Short, so a DB is
# really filled to the limit before the next one is used.
DB_SIZE_CACHE_SECONDS = 30

if not DATABASE_URI:
    raise ValueError("DATABASE_URI is missing.")

if not MULTIPLE_DB:
    DB_URIS = [DATABASE_URI]
else:
    # Use only the URIs that are filled (2, 3, 4, 5 or 6 databases all work),
    # keep the order, and skip an accidental repeat of the same URI.
    _seen = set()
    _active = []
    for _uri in DB_URIS:
        _uri = (_uri or "").strip()
        if _uri and _uri not in _seen:
            _seen.add(_uri)
            _active.append(_uri)
    DB_URIS = _active

clients = []
databases = []
instances = []
MEDIA_MODELS = []

_db_stats_cache = {}

for index, uri in enumerate(DB_URIS):
    client_obj = AsyncIOMotorClient(uri)
    database_obj = client_obj[DATABASE_NAME]
    instance_obj = Instance.from_db(database_obj)

    clients.append(client_obj)
    databases.append(database_obj)
    instances.append(instance_obj)

logger.info(f"{len(DB_URIS)} database(s) configured.")


def create_media_model(index):
    instance_obj = instances[index]
    model_name = f"Media{index + 1}"

    class Meta:
        indexes = ("$file_name",)
        collection_name = COLLECTION_NAME

    attrs = {
        "__module__": __name__,
        "file_id": fields.StrField(attribute="_id"),
        "file_ref": fields.StrField(allow_none=True),
        "file_name": fields.StrField(required=True),
        "file_size": fields.IntField(required=True),
        "file_type": fields.StrField(allow_none=True),
        "mime_type": fields.StrField(allow_none=True),
        "caption": fields.StrField(allow_none=True),
        "Meta": Meta
    }

    model = type(model_name, (Document,), attrs)
    # register() returns the real motor implementation (with find,
    # count_documents, ensure_indexes...). The bare class above is only a template.
    return instance_obj.register(model)


for i in range(len(DB_URIS)):
    model = create_media_model(i)
    model.db = databases[i]
    MEDIA_MODELS.append(model)

Media = MEDIA_MODELS[0]
Media2 = MEDIA_MODELS[1] if len(MEDIA_MODELS) > 1 else Media
Media3 = MEDIA_MODELS[2] if len(MEDIA_MODELS) > 2 else Media
Media4 = MEDIA_MODELS[3] if len(MEDIA_MODELS) > 3 else Media
Media5 = MEDIA_MODELS[4] if len(MEDIA_MODELS) > 4 else Media
Media6 = MEDIA_MODELS[5] if len(MEDIA_MODELS) > 5 else Media

client = clients[0]
db = databases[0]
client2 = clients[1] if len(clients) > 1 else client
db2 = databases[1] if len(databases) > 1 else db


# --------------------------------------------------
# DATABASE SIZE CHECK
# --------------------------------------------------

async def check_db_size(database, force=False):
    """Return the space used by a database in MB.

    Atlas counts storageSize + indexSize against the 512 MB quota,
    so the same numbers are used here.
    """
    key = id(database)
    now = datetime.utcnow()
    cached = _db_stats_cache.get(key)

    if (
        cached
        and not force
        and now - cached["timestamp"] < timedelta(seconds=DB_SIZE_CACHE_SECONDS)
    ):
        return cached["size"]

    try:
        stats = await database.command("dbstats")
        used = stats.get("storageSize", 0) + stats.get("indexSize", 0)
        if not used:
            used = stats.get("dataSize", 0) + stats.get("indexSize", 0)
        size_mb = used / (1024 * 1024)
    except Exception:
        logger.exception("Database size check failed")
        # Unknown size: trust the old reading if there is one, else assume free.
        return cached["size"] if cached else 0

    _db_stats_cache[key] = {"timestamp": now, "size": size_mb}
    return size_mb


def mark_db_full(database):
    """Remember that a database is full so the next save skips it."""
    _db_stats_cache[id(database)] = {
        "timestamp": datetime.utcnow(),
        "size": float(DB_LIMIT),
    }


async def get_target_databases():
    """Databases that still have free space, in the configured order."""
    available = []
    for index, database in enumerate(databases):
        size = await check_db_size(database)
        logger.info(f"Database {index + 1} size: {size:.2f} / {DB_LIMIT} MB")
        if size < DB_LIMIT:
            available.append(index)
    return available


async def get_target_database():
    """First database that still has free space (kept for old callers)."""
    available = await get_target_databases()
    if available:
        return MEDIA_MODELS[available[0]]
    logger.error("All configured databases have reached the size limit.")
    return None


# --------------------------------------------------
# SAVE FILE
# --------------------------------------------------

async def save_file(media):
    try:
        file_id, file_ref = unpack_new_file_id(media.file_id)

        file_name = re.sub(
            r"[_\-\.#+$%^&*()!~`,;:\"'?/<>\[\]{}=|\\]",
            " ",
            str(media.file_name)
        )
        file_name = re.sub(r"\s+", " ", file_name).strip()

        # Check duplicates in all databases
        for model in MEDIA_MODELS:
            exists = await model.collection.count_documents(
                {"file_id": file_id},
                limit=1
            )

            if exists:
                logger.info(f"Duplicate file skipped: {file_name}")
                return False, 0

        candidates = await get_target_databases()

        if not candidates:
            logger.error("All databases are full. Add another DATABASE_URI.")
            return False, 3

        for index in candidates:
            target_model = MEDIA_MODELS[index]

            record = target_model(
                file_id=file_id,
                file_ref=file_ref,
                file_name=file_name,
                file_size=media.file_size,
                file_type=media.file_type,
                mime_type=media.mime_type,
                caption=(
                    media.caption.html
                    if media.caption and INDEX_CAPTION
                    else None
                )
            )

            try:
                await record.commit()
            except DuplicateKeyError:
                logger.info("Duplicate file skipped")
                return False, 0
            except PyMongoError as e:
                # Quota exceeded / DB refuses writes -> go to the next DB.
                logger.warning(
                    f"Database {index + 1} write failed ({e}). "
                    f"Marking it full and moving to the next database."
                )
                mark_db_full(databases[index])
                continue

            logger.info(
                f"File saved successfully in {target_model.__name__}: {file_name}"
            )
            return True, 1

        logger.error("No database accepted the file. All are full.")
        return False, 3

    except ValidationError:
        logger.exception("File validation error")
        return False, 2

    except Exception:
        logger.exception("Error saving file")
        return False, 3


# --------------------------------------------------
# SEARCH FILES
# --------------------------------------------------

async def get_search_results(
    chat_id,
    query,
    file_type=None,
    max_results=None,
    offset=0,
    filter=False
):
    if chat_id is not None:
        settings = await get_settings(int(chat_id))

        if max_results is None:
            try:
                max_results = (
                    10 if settings.get("max_btn")
                    else int(MAX_B_TN)
                )
            except KeyError:
                await save_group_settings(
                    int(chat_id), "max_btn", True
                )
                settings = await get_settings(int(chat_id))
                max_results = (
                    10 if settings.get("max_btn")
                    else int(MAX_B_TN)
                )

    if max_results is None:
        max_results = int(MAX_B_TN)

    if isinstance(query, list):
        terms = [re.escape(q.strip()) for q in query if q.strip()]
        if not terms:
            return [], None, 0
        regex = re.compile("|".join(terms), re.IGNORECASE)
    else:
        query = query.strip()
        if not query:
            return [], None, 0
        if " " in query:
            raw_pattern = r".*".join(
                re.escape(word) for word in query.split()
            )
        else:
            raw_pattern = re.escape(query)
        try:
            regex = re.compile(raw_pattern, re.IGNORECASE)
        except re.error:
            return [], None, 0

    if USE_CAPTION_FILTER:
        filter_mongo = {
            "$or": [
                {"file_name": regex},
                {"caption": regex}
            ]
        }
    else:
        filter_mongo = {"file_name": regex}

    if file_type:
        filter_mongo["file_type"] = file_type

    count_tasks = [
        model.collection.count_documents(filter_mongo)
        for model in MEDIA_MODELS
    ]
    # Fetch enough from every database to apply one combined offset safely.
    fetch_limit = offset + max_results + 1
    find_tasks = [
        model.find(filter_mongo)
        .sort("$natural", -1)
        .limit(fetch_limit)
        .to_list(length=fetch_limit)
        for model in MEDIA_MODELS
    ]

    count_results, find_results = await asyncio.gather(
        asyncio.gather(*count_tasks),
        asyncio.gather(*find_tasks)
    )

    total_results = sum(count_results)
    all_files = []
    for result in find_results:
        all_files.extend(result)

    page_files = all_files[offset:offset + max_results + 1]
    has_next_page = len(page_files) > max_results
    files = page_files[:max_results]
    next_offset = offset + len(files) if has_next_page else ""

    return files, next_offset, total_results


# --------------------------------------------------
# BAD FILE SEARCH
# --------------------------------------------------

async def get_bad_files(query, file_type=None):
    query = query.strip()

    if not query:
        raw_pattern = "."
    elif " " not in query:
        raw_pattern = (
            r"(\b|[\.\+\-_])"
            + re.escape(query)
            + r"(\b|[\.\+\-_])"
        )
    else:
        raw_pattern = re.escape(query).replace(
            r"\ ",
            r".*[\s\.\+\-_()]"
        )

    try:
        regex = re.compile(
            raw_pattern,
            flags=re.IGNORECASE
        )
    except re.error:
        return [], 0

    if USE_CAPTION_FILTER:
        filter_mongo = {
            "$or": [
                {"file_name": regex},
                {"caption": regex}
            ]
        }
    else:
        filter_mongo = {"file_name": regex}

    if file_type:
        filter_mongo["file_type"] = file_type

    tasks = [
        model.find(filter_mongo)
        .sort("$natural", -1)
        .to_list(length=await model.collection.count_documents(filter_mongo))
        for model in MEDIA_MODELS
    ]

    results = await asyncio.gather(*tasks)

    files = []
    for result in results:
        files.extend(result)

    return files, len(files)


# --------------------------------------------------
# GET FILE DETAILS
# --------------------------------------------------

async def get_file_details(query):
    filter_mongo = {"file_id": query}

    tasks = [
        model.find(filter_mongo).to_list(length=1)
        for model in MEDIA_MODELS
    ]

    results = await asyncio.gather(*tasks)

    for result in results:
        if result:
            return result

    return []


# --------------------------------------------------
# DELETE HELPERS
# --------------------------------------------------

async def delete_file_by_id(file_id):
    deleted = 0

    for model in MEDIA_MODELS:
        result = await model.collection.delete_one(
            {"_id": file_id}
        )
        deleted += result.deleted_count

    return deleted


async def delete_all_media():
    for model in MEDIA_MODELS:
        await model.collection.drop()

    logger.warning("All media collections have been dropped.")


# --------------------------------------------------
# FILE ID ENCODING
# --------------------------------------------------

def encode_file_id(s: bytes) -> str:
    r = b""
    n = 0

    for i in s + bytes([22]) + bytes([4]):
        if i == 0:
            n += 1
        else:
            if n:
                r += b"\x00" + bytes([n])
                n = 0

            r += bytes([i])

    return base64.urlsafe_b64encode(r).decode().rstrip("=")


def encode_file_ref(file_ref: bytes) -> str:
    return base64.urlsafe_b64encode(file_ref).decode().rstrip("=")


def unpack_new_file_id(new_file_id):
    decoded = FileId.decode(new_file_id)

    file_id = encode_file_id(
        pack(
            "<iiqq",
            int(decoded.file_type),
            decoded.dc_id,
            decoded.media_id,
            decoded.access_hash
        )
    )

    file_ref = encode_file_ref(decoded.file_reference)

    return file_id, file_ref


# --------------------------------------------------
# FETCH MEDIA FOR MOVIES AND SERIES
# --------------------------------------------------

async def dreamxbotz_fetch_media(limit: int) -> List[dict]:
    try:
        tasks = [
            model.find()
            .sort("$natural", -1)
            .limit(limit)
            .to_list(length=limit)
            for model in MEDIA_MODELS
        ]

        results = await asyncio.gather(*tasks)

        files = []
        for result in results:
            files.extend(result)

        return files[:limit]

    except Exception:
        logger.exception("Error in dreamxbotz_fetch_media")
        return []


async def dreamxbotz_clean_title(
    filename: str,
    is_series: bool = False
) -> str:
    try:
        year_match = re.search(
            r"^(.*?(\d{4}|\(\d{4}\)))",
            filename,
            re.IGNORECASE
        )

        if year_match:
            title = year_match.group(1).replace("(", "").replace(")", "")

            return re.sub(
                r"(?:@[^ \n\r\t.,:;!?()\[\]{}<>\\\/\"'=_%]+|[._\-\[\]@()]+)",
                " ",
                title
            ).strip().title()

        if is_series:
            season_match = re.search(
                r"(.*?)(?:S(\d{1,2})|Season\s*(\d+)|Season(\d+))(?:\s*Combined)?",
                filename,
                re.IGNORECASE
            )

            if season_match:
                title = season_match.group(1).strip()

                season = (
                    season_match.group(2)
                    or season_match.group(3)
                    or season_match.group(4)
                )

                title = re.sub(
                    r"(?:@[^ \n\r\t.,:;!?()\[\]{}<>\\\/\"'=_%]+|[._\-\[\]@()]+)",
                    " ",
                    title
                ).strip().title()

                return f"{title} S{int(season):02}"

        return re.sub(
            r"(?:@[^ \n\r\t.,:;!?()\[\]{}<>\\\/\"'=_%]+|[._\-\[\]@()]+)",
            " ",
            filename
        ).strip().title()

    except Exception:
        logger.exception("Error in dreamxbotz_clean_title")
        return filename


async def dreamxbotz_get_movies(limit: int = 20) -> List[str]:
    try:
        files = await dreamxbotz_fetch_media(limit * 2)

        results = set()

        pattern = (
            r"(?:s\d{1,2}|season\s*\d+|season\d+)"
            r"(?:\s*combined)?"
            r"(?:e\d{1,2}|episode\s*\d+)?\b"
        )

        for file in files:
            file_name = getattr(file, "file_name", "")

            if not re.search(pattern, file_name, re.IGNORECASE):
                title = await dreamxbotz_clean_title(file_name)
                results.add(title)

            if len(results) >= limit:
                break

        return sorted(list(results))[:limit]

    except Exception:
        logger.exception("Error in dreamxbotz_get_movies")
        return []


async def dreamxbotz_get_series(
    limit: int = 30
) -> Dict[str, List[int]]:
    try:
        files = await dreamxbotz_fetch_media(limit * 5)

        grouped = defaultdict(list)

        pattern = (
            r"(.*?)(?:S(\d{1,2})|Season\s*(\d+)|Season(\d+))"
            r"(?:\s*Combined)?"
            r"(?:E(\d{1,2})|Episode\s*(\d+))?\b"
        )

        for file in files:
            file_name = getattr(file, "file_name", "")
            match = re.search(
                pattern,
                file_name,
                re.IGNORECASE
            )

            if match:
                title = await dreamxbotz_clean_title(
                    match.group(1),
                    is_series=True
                )

                season = int(
                    match.group(2)
                    or match.group(3)
                    or match.group(4)
                )

                grouped[title].append(season)

        return {
            title: sorted(set(seasons))[:10]
            for title, seasons in grouped.items()
            if seasons
        }

    except Exception:
        logger.exception("Error in dreamxbotz_get_series")
        return {}


