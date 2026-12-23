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
from portfolio_tracker.screenshots import ReadError  # noqa: E402

NAME = "7/" + "a" * 32 + ".jpg"
JPEG = b"\xff\xd8\xff" + b"x" * 10 + b"\xff\xd9"


def fakes(picture=JPEG, saved=None):
    blobs, table = MagicMock(), MagicMock()
    blobs.get_blob_client.return_value.download_blob.return_value.readall.return_value = picture
    table.get_entity.side_effect = None if saved else ResourceNotFoundError()
    table.get_entity.return_value = saved
    return blobs, table


def saved(table):
    entity = table.upsert_entity.call_args.args[0]
    return entity["PartitionKey"], entity["RowKey"], entity["status"], json.loads(entity["result"])


def test_reads_saves_and_deletes():
    blobs, table = fakes()
    assert function_app.process(NAME, blobs, table, read=lambda jpeg, key: {"trades": [], "key": key}) == "done"
    assert saved(table) == ("7", "a" * 32, "done", {"trades": [], "key": "test-key"})
    blobs.get_blob_client.return_value.delete_blob.assert_called_once()


def test_read_error_is_shown_not_retried():
    def fail(jpeg, key):
        raise ReadError("Try a clearer one")

    blobs, table = fakes()
    assert function_app.process(NAME, blobs, table, read=fail) == "failed"
    assert saved(table)[3] == {"error": "Try a clearer one"}


@pytest.mark.parametrize("picture", [b"not a jpeg", JPEG + b"x" * 3_500_000])
def test_rejects_bad_files_without_calling_gemini(picture):
    blobs, table = fakes(picture)
    assert function_app.process(NAME, blobs, table, read=lambda *_: pytest.fail("called")) == "failed"


def test_unexpected_error_raises_for_retry():
    def boom(jpeg, key):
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
