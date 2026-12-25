"""Reads TradeBook screenshots and PDFs in the background.

Browser uploads tradebook-uploads/{user_id}/{read_id}.jpg with a SAS link -> Event Grid -> queue "tradebook-screenshots"
-> read() below. The result lands in table "tradebookscreenshot" (PartitionKey user_id, RowKey read_id). TradeBook on Render gets upload links and
results from the two HTTP functions below, so it holds no Azure login: NTU's tenant doesn't let students register apps.
"""

import json
import logging
import os
import re
import uuid
import zlib
from datetime import UTC, datetime, timedelta
from functools import cache, partial
from typing import Any

import azure.functions as func
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableServiceClient, UpdateMode
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobSasPermissions, BlobServiceClient, generate_blob_sas

import formats
import screenshots

CONTAINER = "tradebook-uploads"
QUEUE = "tradebook-screenshots"  # the runtime moves failures to QUEUE + "-poison"
TABLE = "tradebookscreenshot"
MAX_BYTES = 3_500_000  # same limit as TradeBook's own upload endpoint
NAME = re.compile(r"^(\d{1,12})/([0-9a-f]{32})\.jpg$")  # {user_id}/{uuid4 hex}.jpg, as TradeBook hands out. A PDF gets the same name: its bytes tell

app = func.FunctionApp()
_credential = DefaultAzureCredential()


@cache  # shared by all calls, so connections stay open
def _blobs() -> BlobServiceClient:
    return BlobServiceClient(os.environ["STORAGE_BLOB_URL"], credential=_credential)


@cache
def _table() -> Any:
    return TableServiceClient(os.environ["STORAGE_TABLE_URL"], credential=_credential).get_table_client(TABLE)


def _blob_name(message: func.QueueMessage) -> str | None:
    """The blob's name inside the container, from an Event Grid BlobCreated event."""
    subject = json.loads(message.get_body())["subject"]  # /blobServices/default/containers/{CONTAINER}/blobs/{name}
    prefix = f"/blobServices/default/containers/{CONTAINER}/blobs/"
    return subject[len(prefix) :] if subject.startswith(prefix) else None


def _pack(body: Any) -> dict[str, Any]:
    """Table Storage takes 32K characters or 64 KB in one property, so a long result is compressed and cut up."""
    text = json.dumps(body)
    if len(text) <= 32_000:
        return {"result": text}
    packed = zlib.compress(text.encode())
    return {f"result{i}": packed[start : start + 64_000] for i, start in enumerate(range(0, len(packed), 64_000))}


def _unpack(entity: Any) -> Any:
    if "result" in entity:
        return json.loads(entity["result"])
    packed = b"".join(entity[f"result{i}"] for i in range(sum(k.startswith("result") for k in entity)))
    return json.loads(zlib.decompress(packed))


def process(name: str, blobs: Any, table: Any, read: Any = screenshots.read_screenshot, message_id: str = "") -> str:
    """Reads one upload and saves the outcome. Returns the status written. Raises only for errors worth a retry."""
    match = NAME.match(name)
    if not match:
        logging.warning("Ignoring unexpected blob %s", name)  # only TradeBook's SAS links can write here, so this is a bug
        return "ignored"
    user_id, read_id = match.groups()
    # Event Grid and queues deliver at least once, so the first message claims the read. When the same message comes back, its
    # earlier try has failed, and it may go on.
    try:
        table.create_entity({"PartitionKey": user_id, "RowKey": read_id, "status": "reading", "message": message_id})
    except ResourceExistsError:
        row = table.get_entity(user_id, read_id)
        if row["status"] != "reading" or row["message"] != message_id:
            return "skipped"

    blob = blobs.get_blob_client(CONTAINER, name)
    try:
        # One byte over the limit is enough to reject it: a huge upload must not fill the memory.
        data = blob.download_blob(offset=0, length=MAX_BYTES + 1, max_concurrency=1).readall()
    except ResourceNotFoundError:
        return "ignored"  # already processed and deleted
    # The SAS link can't cap size or type, so check here what TradeBook checks for direct uploads.
    if len(data) > MAX_BYTES:
        status, body = "failed", {"error": "That file is too large"}
    elif not (
        (data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"))
        or (data.startswith(b"%PDF-") and b"%%EOF" in data[-1024:])  # some PDFs have a few bytes after the end mark
    ):
        status, body = "failed", {"error": "That file isn't a complete JPEG image or PDF"}
    else:
        try:
            status, body = "done", read(data, os.environ["GEMINI_API_KEY"])
        except screenshots.ReadError as e:  # the message is safe to show; retrying won't help
            status, body = "failed", {"error": str(e)}
    table.upsert_entity(
        {"PartitionKey": user_id, "RowKey": read_id, "status": status, **_pack(body)}, mode=UpdateMode.REPLACE
    )
    blob.delete_blob()  # the file holds the user's finances: keep it no longer than needed
    return status


def upload_link(user_id: int, blobs: Any) -> dict[str, str]:
    """A link that can create this one file, once, for a few minutes. It can't read, list or overwrite anything."""
    read_id = uuid.uuid4().hex
    name = f"{user_id}/{read_id}.jpg"
    start = datetime.now(UTC) - timedelta(minutes=5)  # the browser's clock may be behind
    expiry = datetime.now(UTC) + timedelta(minutes=10)
    sas = generate_blob_sas(
        blobs.account_name,
        CONTAINER,
        name,
        user_delegation_key=blobs.get_user_delegation_key(start, expiry),
        permission=BlobSasPermissions(create=True),
        start=start,
        expiry=expiry,
    )
    return {"id": read_id, "url": f"{blobs.url.rstrip('/')}/{CONTAINER}/{name}?{sas}"}


def result(user_id: int, read_id: str, table: Any) -> dict[str, Any]:
    """{"status": "pending"}, or "done" with the trades found, or "failed" with an error the user can read."""
    try:
        entity = table.get_entity(str(user_id), read_id)
    except ResourceNotFoundError:
        return {"status": "pending"}
    if entity["status"] == "reading":
        return {"status": "pending"}
    return {"status": entity["status"], **_unpack(entity)}


def _json(body: Any, status: int = 200) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body), status_code=status, mimetype="application/json")


# Only TradeBook on Render calls these, with the function key. It has already signed the user in and counted the read.
@app.route(route="uploads/{user_id:int}", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def new_upload(req: func.HttpRequest) -> func.HttpResponse:
    return _json(upload_link(int(req.route_params["user_id"]), _blobs()))


@app.route(route="screenshots/{user_id:int}/{read_id}", methods=["GET"], auth_level=func.AuthLevel.FUNCTION)
def get_result(req: func.HttpRequest) -> func.HttpResponse:
    read_id = req.route_params["read_id"]
    if not re.fullmatch(r"[0-9a-f]{32}", read_id):
        return _json({"error": "Unknown read"}, 404)
    return _json(result(int(req.route_params["user_id"]), read_id, _table()))


@app.queue_trigger(arg_name="message", queue_name=QUEUE, connection="AzureWebJobsStorage")  # the queues share the runtime's storage account
def read(message: func.QueueMessage) -> None:
    name = _blob_name(message)
    if name:
        reader = partial(screenshots.read_screenshot, quick=partial(formats.read, _table()))
        logging.info("Screenshot %s: %s", name, process(name, _blobs(), _table(), reader, message.id))


@app.queue_trigger(arg_name="message", queue_name=QUEUE + "-poison", connection="AzureWebJobsStorage")
def give_up(message: func.QueueMessage) -> None:
    """After 5 failed tries the runtime moves the message here. Tell the user instead of leaving them waiting."""
    name = _blob_name(message)
    match = NAME.match(name or "")
    if not match:
        return
    user_id, read_id = match.groups()
    error = {"error": "The screenshot reader isn't available right now. Please try again later."}
    _table().upsert_entity({"PartitionKey": user_id, "RowKey": read_id, "status": "failed", "result": json.dumps(error)})
    try:
        _blobs().get_blob_client(CONTAINER, name).delete_blob()
    except ResourceNotFoundError:
        pass
    logging.error("Screenshot %s gave up after retries", name)
