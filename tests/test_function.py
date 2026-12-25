import base64
import json
import os
import sys
import threading
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

sys.path.insert(0, str(Path(__file__).parents[1] / "function"))
os.environ["GEMINI_API_KEY"] = "test-key"
import function_app  # noqa: E402
import screenshots  # noqa: E402
from screenshots import ReadError  # noqa: E402

NAME = "7/" + "a" * 32 + ".jpg"
JPEG = b"\xff\xd8\xff" + b"x" * 10 + b"\xff\xd9"


def pdf(*pages, password=None):
    """A made-up PDF with these lines of text on each page."""
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(600, 800)
        font = DictionaryObject({NameObject("/" + k): NameObject("/" + v) for k, v in
                                 {"Type": "Font", "Subtype": "Type1", "BaseFont": "Helvetica"}.items()})  # fmt: skip
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F"): font})})
        text = DecodedStreamObject()
        text.set_data(("BT /F 9 Tf 14 TL 40 780 Td " + " ".join(f"({x}) Tj T*" for x in lines) + " ET").encode())
        page[NameObject("/Contents")] = writer._add_object(text)
    if password is not None:
        writer.encrypt(password, owner_password="owner", algorithm="AES-256")
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


PDF = pdf(["one page"])


def fakes(picture=JPEG, saved=None):
    blobs, table = MagicMock(), MagicMock()
    blobs.get_blob_client.return_value.download_blob.return_value.readall.return_value = picture
    table.create_entity.side_effect = ResourceExistsError() if saved else None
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


@pytest.mark.parametrize("picture", [b"not a jpeg", PDF[:-9], JPEG + b"x" * 3_500_000])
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


def gemini(reply=None):
    """A fake Gemini that hands over every "T <quantity>" line it finds on the pages it gets."""
    lock, seen = threading.Lock(), []

    def create(**kwargs):
        file, prompt = kwargs["input"][0]["content"]
        lines = []
        if file["type"] == "document":
            for page in PdfReader(BytesIO(base64.b64decode(file["data"]))).pages:
                lines += page.extract_text().splitlines()
        with lock:
            seen.append((lines, prompt["text"]))
        if reply:
            reply(lines)
        trades = [{**trade("18:02:14").model_dump(), "quantity": x[2:]} for x in lines if x.startswith("T ")]
        call = SimpleNamespace(type="function_call", id="1", name="add_trades", arguments={"broker": None, "trades": trades})
        call.model_dump = lambda: {}
        return SimpleNamespace(steps=[call] if trades else [])

    client = MagicMock(seen=seen)
    client.interactions.create.side_effect = create
    return client


def pages_of(count, per_page=15):
    lines = [f"T {i}" for i in range(1, count + 1)]
    return [lines[i : i + per_page] for i in range(0, count, per_page)]


def quantities(result):
    return [int(t["quantity"]) for t in result["trades"]]


def test_long_pdf_comes_back_whole_and_in_order():
    client = gemini()
    result = screenshots.read_screenshot(pdf(*pages_of(365)), "key", client)
    assert quantities(result) == list(range(1, 366))
    assert result["problems"] == []
    assert len(client.seen) == 5  # 25 pages, 6 at a time


def test_later_parts_get_the_headings_of_page_one():
    client = gemini()
    screenshots.read_screenshot(pdf(["Placed Time Filled Time"], *pages_of(6, 1)), "key", client)
    last = next(prompt for lines, prompt in client.seen if "T 6" in lines)
    assert "Page 7" in last and "Placed Time Filled Time" in last


def test_repeat_trade_on_two_pages_is_kept():
    result = screenshots.read_screenshot(pdf(*pages_of(6, 1), ["T 5"]), "key", gemini())
    assert quantities(result) == [1, 2, 3, 4, 5, 6, 5]


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(screenshots, "RETRY_WAIT", 0)


def test_failed_part_is_read_again_at_the_end_and_keeps_its_place():
    failures = iter([1, 2])  # both models, the first time

    def busy_at_first(lines):
        if "T 8" in lines and next(failures, None):
            raise ConnectionError()

    client = gemini(busy_at_first)
    result = screenshots.read_screenshot(pdf(*pages_of(18, 1)), "key", client)
    assert quantities(result) == list(range(1, 19))
    assert result["problems"] == []
    assert len(client.seen) == 5  # 3 parts, the fallback model, and the last try: the good parts are not sent again


def fail_on(*bad):
    def reply(lines):
        if any(x in lines for x in bad):
            raise ConnectionError()

    return reply


def test_one_failed_part_is_reported_and_the_others_kept():
    result = screenshots.read_screenshot(pdf(*pages_of(18, 1)), "key", gemini(fail_on("T 8")))
    assert quantities(result) == [*range(1, 7), *range(13, 19)]
    assert result["problems"] == ["Pages 7-12 couldn't be read."]


def test_error_if_every_part_fails():
    with pytest.raises(ReadError, match="isn't available"):
        screenshots.read_screenshot(pdf(["T 1"], [], [], [], [], [], ["T 2"]), "key", gemini(fail_on("T 1", "T 2")))


def test_too_many_trades_gives_a_warning_first():
    result = screenshots.read_screenshot(pdf(*pages_of(1005)), "key", gemini())
    assert quantities(result) == list(range(1, 1001))
    assert result["problems"][0] == (
        "Only the first 1000 trades were kept. Split the file into shorter date ranges to get the rest."
    )


def test_line_limit_is_not_told_to_gemini():
    assert "maxItems" not in json.dumps(screenshots.DECLARED)


@pytest.mark.parametrize("file", [JPEG, pdf(["T 1"], [], [], [], [], ["T 2"]), pdf(["T 1"], password="")])
def test_image_and_short_pdf_use_one_request(file):
    client = gemini()
    screenshots.read_screenshot(file, "key", client)
    assert [prompt for _, prompt in client.seen] == [screenshots.SETTINGS.prompt]


@pytest.mark.parametrize(
    ("file", "message"),
    [
        (pdf(["T 1"], password="secret"), "password"),
        (b"%PDF-1.7\nrubbish\n%%EOF\n", "damaged"),
        (pdf(*[[]] * 121), "121 pages"),
    ],
)
def test_bad_pdf_is_refused_before_calling_gemini(file, message):
    client = gemini()
    with pytest.raises(ReadError, match=message):
        screenshots.read_screenshot(file, "key", client)
    assert client.seen == []


def test_gemini_calls_are_capped_for_the_whole_file(monkeypatch):
    monkeypatch.setattr(screenshots, "MAX_CALLS", 5)
    client = gemini()
    result = screenshots.read_screenshot(pdf(*pages_of(60, 1)), "key", client)
    assert len(client.seen) == 5
    assert len(result["problems"]) == 5


def test_parts_stop_when_the_time_is_up(monkeypatch):
    monkeypatch.setattr(screenshots, "READ_SECONDS", 0)
    client = gemini()
    with pytest.raises(ReadError):
        screenshots.read_screenshot(pdf(*pages_of(12, 1)), "key", client)
    assert client.seen == []


class Table:
    """Table Storage in memory."""

    def __init__(self):
        self.rows, self.lock = {}, threading.Lock()

    def create_entity(self, row):
        with self.lock:
            if (row["PartitionKey"], row["RowKey"]) in self.rows:
                raise ResourceExistsError()
            self.rows[row["PartitionKey"], row["RowKey"]] = row

    def upsert_entity(self, row, mode):
        self.rows[row["PartitionKey"], row["RowKey"]] = row

    def get_entity(self, *key):
        if key not in self.rows:
            raise ResourceNotFoundError()
        return self.rows[key]


def test_message_delivered_twice_gives_one_result():
    table, blobs, reads = Table(), fakes()[0], []

    def read(data, key):
        reads.append(1)
        assert function_app.result(7, "a" * 32, table) == {"status": "pending"}
        # a second copy arrives while the first is being read
        assert function_app.process(NAME, blobs, table, read=lambda *_: pytest.fail("called"), message_id="m2") == "skipped"
        return {"trades": []}

    assert function_app.process(NAME, blobs, table, read=read, message_id="m1") == "done"
    assert function_app.process(NAME, blobs, table, read=read, message_id="m1") == "skipped"
    assert len(reads) == 1 and len(table.rows) == 1


def test_failed_try_can_be_repeated_by_its_own_message():
    table, blobs = Table(), fakes()[0]

    def boom(data, key):
        raise ConnectionError()

    with pytest.raises(ConnectionError):
        function_app.process(NAME, blobs, table, read=boom, message_id="m1")
    assert function_app.process(NAME, blobs, table, read=lambda *_: {"trades": []}, message_id="m1") == "done"


def test_long_result_fits_in_the_table_and_comes_back_the_same():
    body = {"trades": [{"n": os.urandom(100).hex()} for _ in range(1000)]}  # random text: hardly compresses
    table = Table()
    function_app.process(NAME, fakes()[0], table, read=lambda *_: body)
    (row,) = table.rows.values()
    assert all(len(v) <= 65_536 for v in row.values()) and sum(map(len, row.values())) < 1_000_000
    assert function_app.result(7, "a" * 32, table) == {"status": "done", **body}
