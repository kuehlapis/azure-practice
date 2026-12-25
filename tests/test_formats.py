import copy
import json
import sys
from functools import partial
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from test_function import Table

import formats
import screenshots

HEADINGS = ["Symbol", "Side", "Status", "Filled/Total Qty", "Price/Avg Price", "Placed Time", "Filled Time"]
WIDTH, HEIGHT = 80, 30


def table_pdf(*pages, outside=""):
    """A made-up PDF with a lined table on each page. "\\n" starts a new line in a cell."""
    writer = PdfWriter()
    for rows in pages:
        page = writer.add_blank_page(700, 800)
        font = DictionaryObject({NameObject("/" + k): NameObject("/" + v) for k, v in
                                 {"Type": "Font", "Subtype": "Type1", "BaseFont": "Helvetica"}.items()})  # fmt: skip
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F"): font})})
        draw = [f"BT /F 7 Tf 30 780 Td ({outside}) Tj ET"]
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                x, y = 30 + c * WIDTH, 720 - r * HEIGHT
                draw.append(f"{x} {y} {WIDTH} {HEIGHT} re S")
                for i, line in enumerate(cell.split("\n")):
                    draw.append(f"BT /F 7 Tf {x + 3} {y + 21 - 8 * i} Td ({line}) Tj ET")
        text = DecodedStreamObject()
        text.set_data("\n".join(draw).encode())
        page[NameObject("/Contents")] = writer._add_object(text)
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def row(symbol="TSLA", side="SELL", status="Filled", qty="4/4", price="@238.50\n238.50", filled="2023/11/14 18:\n02:14 EST"):
    return [f"{symbol}\nSome Company", side, status, qty, price, "2023/10/10 08:\n21:13 EDT", filled]


FORMAT = {
    "symbol": {"column": 1, "take": "first line"},
    "side": {"column": 2, "take": "all"},
    "status": {"column": 3, "take": "all"},
    "quantity": {"column": 4, "take": "before slash"},
    "price": {"column": 5, "take": "after first line"},
    "amount": None,
    "fee": None,
    "currency": None,
    "date": {"column": 7, "take": "all"},
    "time": None,
    "date_format": "%Y/%m/%d",
    "time_format": "%H:%M:%S",
}
TRADE = {
    "symbol": "TSLA", "side": "SELL", "quantity": "4", "price": "238.5", "amount": None, "fee": None, "currency": None,
    "date": "2023-11-14", "time": "18:02:14", "zone": "America/New_York",
}  # fmt: skip


def gemini(fmt=FORMAT, trades=(TRADE,), broker=None):
    """Names the columns when asked for a format. Otherwise reads the file "the slow way", marked by the broker SLOW."""

    def create(**kwargs):
        if kwargs["tools"] == [formats.TOOL]:
            name, args = "save_format", {"broker": broker, "format": fmt, "trades": list(trades)}
        else:
            name, args = "add_trades", {"broker": "SLOW", "trades": [TRADE]}
        call = SimpleNamespace(type="function_call", id="1", name=name, arguments=copy.deepcopy(args))
        call.model_dump = lambda: {}
        return SimpleNamespace(steps=[call])

    client = MagicMock()
    client.interactions.create.side_effect = create
    return client


def read(file, client, store):
    return screenshots.read_screenshot(file, "key", client, partial(formats.read, store))


def test_new_format_is_saved_then_read_without_gemini():
    store, client = Table(), gemini()
    first = read(table_pdf([HEADINGS, row()]), client, store)
    assert first["broker"] is None and first["trades"][0]["at"] == "2023-11-14T23:02:14+00:00"
    assert client.interactions.create.call_count == 1

    pages = [HEADINGS, *[row(qty=f"{i}/{i}") for i in range(1, 16)]], [row(qty=f"{i}/{i}") for i in range(16, 26)]
    again = read(table_pdf(*pages), none := MagicMock(), store)
    assert [t["quantity"] for t in again["trades"]] == [str(i) for i in range(1, 26)]
    none.interactions.create.assert_not_called()


def test_saved_format_holds_no_trades():
    store = Table()
    read(table_pdf([HEADINGS, row()]), gemini(), store)
    (saved,) = store.rows.values()
    assert "TSLA" not in json.dumps(saved) and "238.5" not in json.dumps(saved)


def test_long_price_wrapped_in_its_cell_and_cancelled_orders():
    store = Table()
    read(table_pdf([HEADINGS, row()]), gemini(), store)
    file = table_pdf([HEADINGS, row(price="@MARKET\n246.415429203\n5"), row(status="Cancelled", qty="0/4")])
    result = read(file, MagicMock(), store)
    assert [t["price"] for t in result["trades"]] == ["246.4154292035"]


@pytest.mark.parametrize(
    "client",
    [
        gemini({**FORMAT, "date": {"column": 6, "take": "all"}}, [{**TRADE, "date": "2023-10-10", "time": "08:21:13"}]),
        gemini(trades=[{**TRADE, "quantity": "5"}]),
        gemini({**FORMAT, "status": None}),
        gemini({**FORMAT, "quantity": {"column": 99, "take": "all"}}),
        gemini({"nonsense": 1}),
    ],
    ids=["placed time", "reads a row differently", "ignores status", "no such column", "not a format"],
)
def test_doubtful_format_is_not_saved_and_gemini_reads_the_file(client):
    store = Table()
    assert read(table_pdf([HEADINGS, row()]), client, store)["broker"] == "SLOW"
    assert store.rows == {}


@pytest.mark.parametrize(
    "bad",
    [
        row(symbol="D05"),
        row(side="SHORT"),
        row(status="Partially Filled"),
        row(qty="four/4"),
        row(filled="2023/13/14 18:\n02:14 EST"),
        row(filled="2023/11/14 18:\n02:14 HKT"),
        ["Total", "", "", "", "", "", ""],
    ],
)
def test_one_odd_row_sends_the_whole_file_to_gemini(bad):
    store = Table()
    read(table_pdf([HEADINGS, row()]), gemini(), store)
    assert read(table_pdf([HEADINGS, row(), bad]), gemini(), store)["broker"] == "SLOW"


def test_singapore_and_us_trades_in_one_file():
    store = Table()
    file = table_pdf([HEADINGS, row(), row(symbol="C6L", filled="2025/08/08 13:\n54:17 SGT")])
    trades = read(file, gemini(trades=[TRADE, {**TRADE, "symbol": "C6L.SI", "date": "2025-08-08", "time": "13:54:17",
                                               "zone": "Asia/Singapore"}]), store)["trades"]  # fmt: skip
    assert [(t["symbol"], t["at"]) for t in trades] == [
        ("TSLA", "2023-11-14T23:02:14+00:00"),
        ("C6L.SI", "2025-08-08T05:54:17+00:00"),
    ]
    assert len(store.rows) == 1


def test_letters_only_singapore_code_needs_proof_that_times_are_local():
    store, hmn = Table(), row(symbol="HMN", filled="2025/08/08 13:\n54:17 SGT")
    read(table_pdf([HEADINGS, row()]), gemini(), store)
    mixed = read(table_pdf([HEADINGS, row(), hmn]), MagicMock(), store)
    assert [t["symbol"] for t in mixed["trades"]] == ["TSLA", "HMN.SI"]
    assert read(table_pdf([HEADINGS, hmn]), gemini(), store)["broker"] == "SLOW"


@pytest.mark.parametrize(
    ("symbol", "currency", "zone"),
    [("AJBU", None, "Asia/Singapore"), ("AAPL", None, None), ("D05", "USD", None), ("0700", None, "Asia/Singapore"), ("AAPL", "SGD", None)],
)
def test_ticker_of_an_uncertain_market_is_refused(symbol, currency, zone):
    with pytest.raises(formats.Doubt):
        formats._ticker(symbol, currency, zone)


def test_page_without_a_table_or_trades_outside_it_go_to_gemini():
    store = Table()
    read(table_pdf([HEADINGS, row()]), gemini(), store)
    assert read(table_pdf([HEADINGS, row()], []), gemini(), store)["broker"] == "SLOW"
    assert read(table_pdf([HEADINGS, row()], outside="BUY 5 AAPL"), gemini(), store)["broker"] == "SLOW"


@pytest.mark.parametrize(("day", "saved"), [("05/04/2023", 0), ("25/04/2023", 1)])
def test_day_and_month_must_be_clear_before_saving(day, saved):
    store = Table()
    iso = "-".join(reversed(day.split("/")))
    client = gemini({**FORMAT, "date_format": "%d/%m/%Y"}, [{**TRADE, "date": iso}])
    read(table_pdf([HEADINGS, row(filled=f"{day} 18:\n02:14 EST")]), client, store)
    assert len(store.rows) == saved


def test_broker_is_given_only_if_the_file_shows_it():
    store = Table()
    client = gemini(broker="Acme")
    assert read(table_pdf([HEADINGS, row()], outside="Acme Securities"), client, store)["broker"] == "Acme"
    assert read(table_pdf([HEADINGS, row()], outside="Other"), MagicMock(), store)["broker"] is None


def test_table_storage_trouble_falls_back_to_gemini():
    store = MagicMock()
    store.get_entity.side_effect = ConnectionError()
    assert read(table_pdf([HEADINGS, row()]), gemini(), store)["broker"] == "SLOW"
