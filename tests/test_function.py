import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from azure.core.exceptions import ResourceNotFoundError

sys.path.insert(0, str(Path(__file__).parents[1] / "function"))
os.environ["GEMINI_API_KEY"] = "test-key"
import function_app  # noqa: E402
import screenshots  # noqa: E402
from screenshots import ReadError  # noqa: E402

NAME = "7/" + "a" * 32 + ".jpg"
JPEG = b"\xff\xd8\xff" + b"x" * 10 + b"\xff\xd9"
PDF = b"%PDF-1.7\n" + b"x" * 10 + b"\n%%EOF\n"


def fakes(picture=JPEG, saved=None):
    blobs, table = MagicMock(), MagicMock()
    blobs.get_blob_client.return_value.download_blob.return_value.readall.return_value = picture
    table.get_entity.side_effect = None if saved else ResourceNotFoundError()
    table.get_entity.return_value = saved
    return blobs, table


def saved(table):
    entity = table.upsert_entity.call_args.args[0]
    return entity["PartitionKey"], entity["RowKey"], entity["status"], json.loads(entity["result"])


@pytest.mark.parametrize("file", [JPEG, PDF])
def test_reads_saves_and_deletes(file):
    blobs, table = fakes(file)
    assert function_app.process(NAME, blobs, table, read=lambda data, key: {"trades": [], "key": key}) == "done"
    assert saved(table) == ("7", "a" * 32, "done", {"trades": [], "key": "test-key"})
    blobs.get_blob_client.return_value.delete_blob.assert_called_once()


def test_read_error_is_shown_not_retried():
    def fail(data, key):
        raise ReadError("Try a clearer one")

    blobs, table = fakes()
    assert function_app.process(NAME, blobs, table, read=fail) == "failed"
    assert saved(table)[3] == {"error": "Try a clearer one"}


@pytest.mark.parametrize("picture", [b"not a jpeg", PDF[:-7], JPEG + b"x" * 3_500_000])
def test_rejects_bad_files_without_calling_gemini(picture):
    blobs, table = fakes(picture)
    assert function_app.process(NAME, blobs, table, read=lambda *_: pytest.fail("called")) == "failed"


@pytest.mark.parametrize(("file", "kind", "mime"), [(JPEG, "image", "image/jpeg"), (PDF, "document", "application/pdf")])
def test_gemini_is_told_the_file_type(file, kind, mime):
    client = MagicMock()
    client.interactions.create.return_value.steps = []
    screenshots.read_screenshot(file, "key", client)
    sent = client.interactions.create.call_args.kwargs["input"][0]["content"][0]
    assert (sent["type"], sent["mime_type"]) == (kind, mime)


def trade(time):
    return screenshots.ReadTrade(
        symbol="TSLA", side="SELL", quantity="4", price="238.50", amount=None, fee=None, currency=None,
        date="2023-11-14", time=time, zone="America/New_York",
    )  # fmt: skip


@pytest.mark.parametrize(
    ("time", "at"), [("18:02:14", "2023-11-14T23:02:14+00:00"), ("18:02", "2023-11-14T23:02:00+00:00")]
)
def test_trade_time_keeps_seconds_if_shown(time, at):
    result = screenshots.Found(trades=[trade(time)]).result()["trades"][0]
    assert (result["time"], result["at"]) == (time, at)


@pytest.mark.parametrize("time", ["9:26", "24:00", "18:02:60", "6:02 PM"])
def test_bad_time_goes_back_to_the_model(time):
    with pytest.raises(ValueError):
        trade(time)


def test_reads_share_one_gemini_client():
    assert screenshots._client("key") is screenshots._client("key")


def test_file_gemini_cannot_open_mentions_the_password():
    client = MagicMock()
    error = Exception("bad document")
    error.status_code = 400
    client.interactions.create.side_effect = error
    with pytest.raises(ReadError, match="password"):
        screenshots.read_screenshot(PDF, "key", client)


def test_never_downloads_more_than_the_limit():
    blobs, table = fakes()
    function_app.process(NAME, blobs, table, read=lambda *_: {})
    asked = blobs.get_blob_client.return_value.download_blob.call_args.kwargs
    assert (asked["offset"], asked["length"]) == (0, function_app.MAX_BYTES + 1)


def test_unexpected_error_raises_for_retry():
    def boom(data, key):
        raise ConnectionError()

    blobs, table = fakes()
    with pytest.raises(ConnectionError):
        function_app.process(NAME, blobs, table, read=boom)
    table.upsert_entity.assert_not_called()
    blobs.get_blob_client.return_value.delete_blob.assert_not_called()


def test_second_delivery_is_skipped():
    blobs, table = fakes(saved={"status": "done"})
    assert function_app.process(NAME, blobs, table, read=lambda *_: pytest.fail("called")) == "skipped"


def test_link_creates_one_picture_in_the_users_folder():
    from urllib.parse import parse_qs, urlparse

    from azure.storage.blob import UserDelegationKey

    key = UserDelegationKey()
    key.signed_oid = key.signed_tid = key.signed_service = key.signed_version = "x"
    key.signed_start = key.signed_expiry = "2026-01-01T00:00:00Z"
    key.value = "a2V5"
    blobs = MagicMock(account_name="acct", url="https://acct.blob.core.windows.net/")
    blobs.get_user_delegation_key.return_value = key
    link = function_app.upload_link(7, blobs)
    url = urlparse(link["url"])
    assert url.path == f"/tradebook-uploads/7/{link['id']}.jpg"
    assert function_app.NAME.match(url.path.removeprefix("/tradebook-uploads/"))  # the reader accepts what the link creates
    assert parse_qs(url.query)["sp"] == ["c"]  # create only: no read, overwrite, list or delete


@pytest.mark.parametrize(
    ("entity", "expected"),
    [
        (ResourceNotFoundError(), {"status": "pending"}),
        ({"status": "done", "result": '{"trades": []}'}, {"status": "done", "trades": []}),
        ({"status": "failed", "result": '{"error": "blurry"}'}, {"status": "failed", "error": "blurry"}),
    ],
)
def test_result(entity, expected):
    table = MagicMock()
    table.get_entity.side_effect = entity if isinstance(entity, Exception) else None
    table.get_entity.return_value = entity
    assert function_app.result(7, "a" * 32, table) == expected
    table.get_entity.assert_called_once_with("7", "a" * 32)


@pytest.mark.parametrize("name",["7/../x.jpg", "abc/" + "a" * 32 + ".jpg", "7/" + "a" * 32 + ".png"])
def test_ignores_names_tradebook_never_hands_out(name):
    blobs, table = fakes()
    assert function_app.process(name, blobs, table) == "ignored"
