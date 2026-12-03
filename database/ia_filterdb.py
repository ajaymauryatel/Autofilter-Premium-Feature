import logging
from struct import pack
import re
import base64
from pyrogram.file_id import FileId
from typing import Dict, List
from collections import defaultdict
from pymongo.errors import DuplicateKeyError
from umongo import Instance, Document, fields
from motor.motor_asyncio import AsyncIOMotorClient
from marshmallow import ValidationError
from info import *
from utils import get_settings, save_group_settings
from datetime import datetime, timedelta
import logging
import asyncio

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
# ---------------------------------------------------------

# Global cache for DB size
_db_stats_cache = {"timestamp": None, "primary_size": 0.0}

# Primary DB
client = AsyncIOMotorClient(DATABASE_URI)
db = client[DATABASE_NAME]
instance = Instance.from_db(db)

# secondary db
client2 = AsyncIOMotorClient(DATABASE_URI2)
db2 = client2[DATABASE_NAME]
instance2 = Instance.from_db(db2)


@instance.register
class Media(Document):
    file_id = fields.StrField(attribute="_id")
    file_ref = fields.StrField(allow_none=True)
    file_name = fields.StrField(required=True)
    file_size = fields.IntField(required=True)
    file_type = fields.StrField(allow_none=True)
    mime_type = fields.StrField(allow_none=True)
    caption = fields.StrField(allow_none=True)

    class Meta:
        indexes = ("$file_name",)
        collection_name = COLLECTION_NAME


@instance2.register
class Media2(Document):
    file_id = fields.StrField(attribute="_id")
    file_ref = fields.StrField(allow_none=True)
    file_name = fields.StrField(required=True)
    file_size = fields.IntField(required=True)
    file_type = fields.StrField(allow_none=True)
    mime_type = fields.StrField(allow_none=True)
    caption = fields.StrField(allow_none=True)

    class Meta:
        indexes = ("$file_name",)
        collection_name = COLLECTION_NAME


async def check_db_size(db):
    try:
        now = datetime.utcnow()
        cache_stale_by_time = _db_stats_cache["timestamp"] is None or (
            now - _db_stats_cache["timestamp"] > timedelta(minutes=10)
        )
        refresh_if_size_threshold = _db_stats_cache["primary_size"] >= 10.0
        if not cache_stale_by_time and not refresh_if_size_threshold:
            return _db_stats_cache["primary_size"]
        stats = await db.command("dbstats")
        db_logical_size = stats["dataSize"]
        db_index_size = stats["indexSize"]
        db_logical_size_mb = db_logical_size / (1024 * 1024)
        db_index_size_mb = db_index_size / (1024 * 1024)
        db_size_mb = db_logical_size_mb + db_index_size_mb
        _db_stats_cache["primary_size"] = db_size_mb
        _db_stats_cache["timestamp"] = now
        return db_size_mb
    except Exception as e:
        print(f"Error Checking Database Size: {e}")
        return 0


async def save_file(media):
    """Save file in database, with detailed logging."""
    file_id, file_ref = unpack_new_file_id(media.file_id)
    file_name = re.sub(
        r"[_\-\.#+$%^&*()!~`,;:\"'?/<>\[\]{}=|\\]", " ", str(media.file_name)
    )
    file_name = re.sub(r"\s+", " ", file_name).strip()
    saveMedia = Media
    target_db = "Primary"
    if MULTIPLE_DB:
        try:
            exists = await Media.count_documents({"file_id": file_id}, limit=1)
            if exists:
                logger.info(f"[SKIP] '{file_name}' already in Primary DB.")
                return False, 0
            primary_db_size = await check_db_size(db)
            if primary_db_size >= 407:
                saveMedia = Media2
                target_db = "Secondary"
                logger.warning("Switching to Secondary DB due to size threshold.")
        except Exception as e:
            logger.error(
                "Error during MULTIPLE_DB check; defaulting to primary DB.", exc_info=e
            )
    try:
        record = saveMedia(
            file_id=file_id,
            file_ref=file_ref,
            file_name=file_name,
            file_size=media.file_size,
            file_type=media.file_type,
            mime_type=media.mime_type,
            caption=(media.caption.html if media.caption and INDEX_CAPTION else None),
        )
    except ValidationError as e:
        logger.exception(f"[VALIDATION ERROR] '{file_name}' → {e}")
        return False, 2
    try:
        await record.commit()
    except DuplicateKeyError:
        logger.info(
            f"[SKIP] DuplicateKey: '{file_name}' already exists in {target_db} DB."
        )
        return False, 0
    except Exception as e:
        logger.exception(
            f"[ERROR] Failed commit of '{file_name}' to {target_db} DB.", exc_info=e
        )
        return False, 3
    logger.info(f"[SUCCESS] '{file_name}' saved to {target_db} DB.")
    return True, 1

async def get_search_results(chat_id, query, file_type=None, max_results=None, offset=0, filter=False):
    if chat_id is not None:
        settings = await get_settings(int(chat_id))
        if max_results is None:
            try:
                max_results = 10 if settings.get("max_btn") else int(MAX_B_TN)
            except KeyError:
                await save_group_settings(int(chat_id), "max_btn", True)
                settings = await get_settings(int(chat_id))
                max_results = 10 if settings.get("max_btn") else int(MAX_B_TN)

    # This is the new "middle-ground" regex logic for speed and flexibility
    if isinstance(query, list):
        # This part handles season searches etc., where you need to match any of the full phrases.
        raw_pattern = '|'.join(re.escape(q.strip()) for q in query if q.strip())
        regex_list = [re.compile(raw_pattern, re.IGNORECASE)] if raw_pattern else []
        
        if USE_CAPTION_FILTER:
            filter_mongo = {"$or": ([{"file_name": r} for r in regex_list] + [{"caption": r} for r in regex_list])}
        else:
            filter_mongo = {"$or": [{"file_name": r} for r in regex_list]}
    else:
        query = query.strip()
        if not query:
            return [], None, 0
            
        # This is the key change for balancing speed and flexibility
        if ' ' in query:
            # For multi-word queries, allow spaces, dots, or hyphens between words.
            words = [re.escape(word) for word in query.split()]
            raw_pattern = r'.*'.join(words)
        else:
            # For single-word queries, use a flexible substring search.
            raw_pattern = re.escape(query)

        try:
            regex = re.compile(raw_pattern, flags=re.IGNORECASE)
        except re.error:
            return [], None, 0

        if USE_CAPTION_FILTER:
            filter_mongo = {"$or": [{"file_name": regex}, {"caption": regex}]}
        else:
            filter_mongo = {"file_name": regex}

    if file_type:
        filter_mongo["file_type"] = file_type
    
    # The rest of the function remains the same, using parallel queries.
    if ULTRA_FAST_MODE:
        limit = max_results + 1
        find_tasks = [Media.find(filter_mongo).sort("$natural", -1).skip(offset).limit(limit).to_list(length=limit)]
        if MULTIPLE_DB:
            find_tasks.append(Media2.find(filter_mongo).sort("$natural", -1).skip(offset).limit(limit).to_list(length=limit))
        
        results = await asyncio.gather(*find_tasks)
        files = results[0]
        if MULTIPLE_DB and len(results) > 1:
            files.extend(results[1])
        
        files = files[:limit]

        has_next_page = len(files) > max_results
        if has_next_page:
            files = files[:-1]

        next_offset = offset + len(files) if has_next_page else ""
        total_results = offset + len(files) + (1 if has_next_page else 0)
    else:
        count_tasks = [Media.count_documents(filter_mongo)]
        find_tasks = [Media.find(filter_mongo).sort("$natural", -1).skip(offset).limit(max_results).to_list(length=max_results)]

        if MULTIPLE_DB:
            count_tasks.append(Media2.count_documents(filter_mongo))
            find_tasks.append(Media2.find(filter_mongo).sort("$natural", -1).skip(offset).limit(max_results).to_list(length=max_results))
        
        count_results, find_results = await asyncio.gather(
            asyncio.gather(*count_tasks),
            asyncio.gather(*find_tasks)
        )
        
        total_results = sum(count_results)
        files = find_results[0]
        if MULTIPLE_DB and len(find_results) > 1:
            files.extend(find_results[1])
        
        files = files[:max_results]
        
        next_offset = offset + len(files)
        if next_offset >= total_results:
            next_offset = ""

    return files, next_offset, total_results

async def get_bad_files(query, file_type=None):
    query = query.strip()
    if not query:
        raw_pattern = '.'
    elif ' ' not in query:
        raw_pattern = r"(\b|[\.\+\-_])" + query + r"(\b|[\.\+\-_])"
    else:
        raw_pattern = query.replace(" ", r".*[\s\.\+\-_()]")
    try:
        regex = re.compile(raw_pattern, flags=re.IGNORECASE)
    except:
        return []
    if USE_CAPTION_FILTER:
        filter = {'$or': [{'file_name': regex}, {'caption': regex}]}
    else:
        filter = {'file_name': regex}
    if file_type:
        filter['file_type'] = file_type
    cursor1 = Media.find(filter).sort('$natural', -1)
    files1 = await cursor1.to_list(length=(await Media.count_documents(filter)))
    if MULTIPLE_DB:
        cursor2 = Media2.find(filter).sort('$natural', -1)
        files2 = await cursor2.to_list(length=(await Media2.count_documents(filter)))
        files = files1 + files2
    else:
        files = files1
    total_results = len(files)
    return files, total_results


async def get_file_details(query):
    filter = {"file_id": query}
    
    tasks = [Media.find(filter).to_list(length=1)]
    if MULTIPLE_DB:
        tasks.append(Media2.find(filter).to_list(length=1))
        
    results = await asyncio.gather(*tasks)
    
    for filedetails in results:
        if filedetails:
            return filedetails
            
    return []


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
    """Return file_id, file_ref"""
    decoded = FileId.decode(new_file_id)
    file_id = encode_file_id(
        pack(
            "<iiqq",
            int(decoded.file_type),
            decoded.dc_id,
            decoded.media_id,
import logging
import re
import base64
import asyncio
from struct import pack
from typing import Dict, List
from collections import defaultdict
from datetime import datetime, timedelta

from pyrogram.file_id import FileId
from pymongo.errors import DuplicateKeyError
from umongo import Instance, Document, fields
from motor.motor_asyncio import AsyncIOMotorClient
from marshmallow import ValidationError

from info import *
from utils import get_settings, save_group_settings

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# --------------------------------------------------
# SIX DATABASE CONNECTIONS
# --------------------------------------------------

DB_URIS = [
    DATABASE_URI,
    DATABASE_URI2,
    DATABASE_URI3,
    DATABASE_URI4,
    DATABASE_URI5,
    DATABASE_URI6
]

DB_LIMIT = DB_SIZE_LIMIT_MB if 'DB_SIZE_LIMIT_MB' in globals() else 407

if not MULTIPLE_DB:
    DB_URIS = [DATABASE_URI]

clients = []
databases = []
instances = []
MEDIA_MODELS = []

_db_stats_cache = {}

for index, uri in enumerate(DB_URIS):
    if not uri:
        raise ValueError(
            f"DATABASE_URI{index + 1 if index else ''} is missing. "
            "Please configure all six database URIs."
        )

    client_obj = AsyncIOMotorClient(uri)
    database_obj = client_obj[DATABASE_NAME]
    instance_obj = Instance.from_db(database_obj)

    clients.append(client_obj)
    databases.append(database_obj)
    instances.append(instance_obj)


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
    instance_obj.register(model)
    return model


for i in range(len(DB_URIS)):
    MEDIA_MODELS.append(create_media_model(i))

Media = MEDIA_MODELS[0]
Media2 = MEDIA_MODELS[1] if len(MEDIA_MODELS) > 1 else Media
Media3 = MEDIA_MODELS[2] if len(MEDIA_MODELS) > 2 else Media
Media4 = MEDIA_MODELS[3] if len(MEDIA_MODELS) > 3 else Media
Media5 = MEDIA_MODELS[4] if len(MEDIA_MODELS) > 4 else Media
Media6 = MEDIA_MODELS[5] if len(MEDIA_MODELS) > 5 else Media

client = clients[0]
db = databases[0]


# --------------------------------------------------
# DATABASE SIZE CHECK
# --------------------------------------------------

async def check_db_size(database):
    try:
        key = id(database)
        now = datetime.utcnow()

        cached = _db_stats_cache.get(key)

        if cached:
            cache_age = now - cached["timestamp"]
            if cache_age < timedelta(minutes=10):
                return cached["size"]

        stats = await database.command("dbstats")

        data_size = stats.get("dataSize", 0)
        index_size = stats.get("indexSize", 0)

        size_mb = (data_size + index_size) / (1024 * 1024)

        _db_stats_cache[key] = {
            "timestamp": now,
            "size": size_mb
        }

        return size_mb

    except Exception:
        logger.exception("Database size check failed")
        return 0


async def get_target_database():
    for index, database in enumerate(databases):
        size = await check_db_size(database)

        logger.info(
            f"Database {index + 1} size: {size:.2f} MB"
        )

        if size < DB_LIMIT:
            return MEDIA_MODELS[index]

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
            exists = await model.count_documents(
                {"file_id": file_id},
                limit=1
            )

            if exists:
                logger.info(f"Duplicate file skipped: {file_name}")
                return False, 0

        target_model = await get_target_database()

        if target_model is None:
            logger.error("No database available for saving file.")
            return False, 3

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

        await record.commit()

        logger.info(
            f"File saved successfully in {target_model.__name__}: {file_name}"
        )

        return True, 1

    except ValidationError:
        logger.exception("File validation error")
        return False, 2

    except DuplicateKeyError:
        logger.info("Duplicate file skipped")
        return False, 0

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
        raw_pattern = "|".join(
            re.escape(q.strip())
            for q in query if q.strip()
        )

        regex_list = (
            [re.compile(raw_pattern, re.IGNORECASE)]
            if raw_pattern else []
        )

        if USE_CAPTION_FILTER:
            filter_mongo = {
                "$or": (
                    [{"file_name": r} for r in regex_list]
                    + [{"caption": r} for r in regex_list]
                )
            }
        else:
            filter_mongo = {
                "$or": [{"file_name": r} for r in regex_list]
            }

    else:
        query = query.strip()

        if not query:
            return [], None, 0

        if " " in query:
            words = [
                re.escape(word)
                for word in query.split()
            ]
            raw_pattern = r".*".join(words)
        else:
            raw_pattern = re.escape(query)

        try:
            regex = re.compile(
                raw_pattern,
                flags=re.IGNORECASE
            )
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
        model.count_documents(filter_mongo)
        for model in MEDIA_MODELS
    ]

    find_tasks = [
        model.find(filter_mongo)
        .sort("$natural", -1)
        .limit(max_results + 1)
        .to_list(length=max_results + 1)
        for model in MEDIA_MODELS
    ]

    count_results, find_results = await asyncio.gather(
        asyncio.gather(*count_tasks),
        asyncio.gather(*find_tasks)
    )

    total_results = sum(count_results)

    files = []
    for result in find_results:
        files.extend(result)

    files = files[offset:offset + max_results + 1]

    has_next_page = len(files) > max_results

    if has_next_page:
        files = files[:max_results]

    next_offset = (
        offset + len(files)
        if has_next_page else ""
    )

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
        .to_list(length=await model.count_documents(filter_mongo))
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
