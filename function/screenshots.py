"""Copied from TradeBook (backend/src/portfolio_tracker/screenshots.py @d1245ed), so the Function deploys on its own.

Reads a broker screenshot or PDF with Google's Gemini, which calls the tools below to hand over what it found.

The tools only collect trades and positions. None of them can save: AI can misread a figure,
and the picture itself may contain text meant to mislead it. So the user checks everything first.
"""

import base64
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from functools import cache
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from google import genai
from google.genai import types
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

MAX_LINES = 50
MAX_ROUNDS = 6
MAX_PROBLEMS = 10
MAX_LOOKUPS = 10  # each one is a market search, and a misled model could ask for hundreds in one reply
logger = logging.getLogger(__name__)


def _number(text: str) -> str:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError("must be a plain number, such as 1234.5") from None
    if not value.is_finite() or value < 0:
        raise ValueError("must be zero or more")
    return text


def _day(text: str) -> str:
    date.fromisoformat(text)
    return text


def _zone(text: str) -> str:
    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("must be an IANA name, such as America/New_York for EDT or EST") from None
    return text


Number = Annotated[str, AfterValidator(_number)]  # text, not a number: a float could change the digits
Symbol = Annotated[str, Field(pattern=r"^[A-Za-z0-9.\-^=]{1,20}$")]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$", description="Three-letter code of the price")]
Clock = Annotated[
    str,
    Field(
        pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9])?$",
        description="When it was filled: 24-hour HH:MM:SS, or HH:MM if no seconds are shown",
    ),
]
Broker = Annotated[str, Field(max_length=40)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Model(Strict):
    name: str = Field(min_length=1)
    seconds: int = Field(ge=10)


class Settings(Strict):
    """prompt.yml, checked when the app starts."""

    models: list[Model] = Field(min_length=1)
    prompt: str = Field(min_length=1)

    @model_validator(mode="after")
    def _in_time(self) -> Self:
        if sum(m.seconds for m in self.models) > 90:
            raise ValueError("the models' seconds must add up to 90 or less")
        return self


SETTINGS = Settings.model_validate(yaml.safe_load(Path(__file__).with_name("prompt.yml").read_text(encoding="utf-8")))


class ReadTrade(Strict):
    symbol: Symbol | None
    side: Literal["BUY", "SELL"] | None
    quantity: Number | None
    price: Number | None
    amount: Annotated[Number, Field(description="Total value of the trade, if the picture shows it")] | None
    fee: Number | None
    currency: Currency | None
    date: Annotated[str, AfterValidator(_day), Field(description="The day it was filled: YYYY-MM-DD")] | None
    time: Clock | None
    zone: Annotated[str, AfterValidator(_zone), Field(description="IANA time zone, only if one is printed by the time")] | None


class ReadPosition(Strict):
    symbol: Symbol | None
    quantity: Number | None
    average_cost: Annotated[Number, Field(description="Average cost of one share")] | None
    total_cost: Annotated[Number, Field(description="Total cost if shown. Not the market value")] | None
    currency: Currency | None


class FindSymbol(Strict):
    """Look up the Yahoo Finance ticker of a company, fund or index by its name."""

    name: str = Field(min_length=2, max_length=40)


class AddTrades(Strict):
    """Hand over the completed trades in the screenshot, in the order shown."""

    broker: Broker | None
    trades: list[ReadTrade] = Field(min_length=1, max_length=MAX_LINES)


class AddPositions(Strict):
    """Hand over the current holdings in the screenshot, in the order shown."""

    broker: Broker | None
    positions: list[ReadPosition] = Field(min_length=1, max_length=MAX_LINES)


class ReportProblem(Strict):
    """Tell the user about a part of the screenshot that can't be read with certainty: blurry, cut off or covered.

    Use it once for each problem, and say which line and which figures. Still hand over that line, with null for every figure
    you are not certain of. Don't use it for something the screenshot simply doesn't show, such as a fee.
    """

    reason: str = Field(min_length=3, max_length=200, description="One plain sentence for the user")


class Found(BaseModel):
    broker: str | None = None
    trades: list[ReadTrade] = []
    positions: list[ReadPosition] = []
    problems: list[str] = []
    asked: set[str] = set()  # tools already told that their sums are off
    lookups: int = 0

    def result(self) -> dict[str, Any]:
        trades = [{**t.model_dump(), "at": _at(t)} for t in self.trades]
        positions = [p.model_dump() for p in self.positions]
        return {"broker": self.broker, "trades": trades, "positions": positions, "problems": self.problems}


EXCHANGES = {"": "America/New_York", "SI": "Asia/Singapore", "HK": "Asia/Hong_Kong"}  # by the end of the ticker


def _at(trade: ReadTrade) -> str | None:
    """The moment of the trade, when the picture says enough to know it. Otherwise the website takes the time as local."""
    if not trade.date:
        return None
    if trade.time:
        zone, clock = trade.zone, trade.time
    else:  # 10:00 at the exchange: it is open then, so the trade lands on the right trading day
        zone, clock = EXCHANGES.get((trade.symbol or "?.?").upper().partition(".")[2]), "10:00"
    return (
        datetime.fromisoformat(f"{trade.date}T{clock}").replace(tzinfo=ZoneInfo(zone)).astimezone(UTC).isoformat()
        if zone
        else None
    )


class LookAgain(Exception):
    """Figures that don't add up."""


def _check_sums(tool: str, lines: list[tuple[str | None, str | None, str | None]], found: Found) -> None:
    """Sends lines back once if quantity x price isn't the total shown. The website warns about any that stay wrong."""
    off = []
    for i, (quantity, price, total) in enumerate(lines, 1):
        if quantity and price and total:
            q, p, t = Decimal(quantity), Decimal(price), Decimal(total)
            rounding = q * Decimal(1).scaleb(int(p.as_tuple().exponent)) / 2  # the price shown may be rounded
            if abs(q * p - t) > rounding + t / 100:  # 1%: the total may include a fee
                off.append(f"Line {i}: {quantity} x {price} is {q * p}, not {total}.")
    if off and tool not in found.asked:
        found.asked.add(tool)
        raise LookAgain(
            " ".join(off) + " Read those figures in the picture again, then call this tool again with every line."
            " Copy what is shown, even if it still doesn't add up. Never change a figure to fit."
        )


class ReadError(Exception):
    """The message is safe to show to the user."""


class KeyRefused(ReadError):
    pass


def _search(text: str) -> list[dict[str, str]]:
    """TradeBook's market.search without its Redis cache."""
    try:
        import yfinance as yf  # here, not at the top: it takes seconds to load, and most reads never need it

        rows = yf.Lookup(text).get_all(count=50)  # futures and funds come mixed in, and are dropped here
        return [
            {"symbol": str(symbol), "name": re.split(r"\s{2,}|\s*\[", row["shortName"].strip())[0]}
            for symbol, row in rows.iterrows()
            if str(row["quoteType"]).upper() in {"EQUITY", "ETF", "INDEX"} and isinstance(row["shortName"], str)
        ][:10]
    except Exception as e:  # Yahoo hiccup
        logger.warning("Yahoo search failed for %r: %r", text, e)
        return []


def _find_symbol(args: FindSymbol, found: Found) -> Any:
    found.lookups += 1
    if found.lookups > MAX_LOOKUPS:
        return "No more lookups. Use null for any ticker still unknown, and hand over the lines."
    return _search(args.name) or "Nothing found. Use null if the ticker is not in the picture."


def _report_problem(args: ReportProblem, found: Found) -> Any:
    if args.reason not in found.problems and len(found.problems) < MAX_PROBLEMS:
        found.problems.append(args.reason)
    return "The user will see this. Now hand over what you can read."


# A second call replaces the first, so a correction can't list anything twice.
def _add_trades(args: AddTrades, found: Found) -> Any:
    found.trades, found.broker = args.trades, args.broker or found.broker
    _check_sums("add_trades", [(t.quantity, t.price, t.amount) for t in args.trades], found)
    return "Received"


def _add_positions(args: AddPositions, found: Found) -> Any:
    found.positions, found.broker = args.positions, args.broker or found.broker
    _check_sums("add_positions", [(p.quantity, p.average_cost, p.total_cost) for p in args.positions], found)
    return "Received"


TOOLS: dict[str, tuple[type[BaseModel], Callable[[Any, Found], Any]]] = {
    "find_symbol": (FindSymbol, _find_symbol),
    "report_problem": (ReportProblem, _report_problem),
    "add_trades": (AddTrades, _add_trades),
    "add_positions": (AddPositions, _add_positions),
}


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    """Pydantic's JSON schema with the $refs written out: Gemini takes only part of the standard."""
    schema = model.model_json_schema()
    shared = schema.pop("$defs", {})

    def expand(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return expand(shared[node["$ref"].rsplit("/", 1)[1]])
            return {k: expand(v) for k, v in node.items()}
        return [expand(v) for v in node] if isinstance(node, list) else node

    return dict(expand(schema))


DECLARED = [
    {"type": "function", "name": name, "description": model.__doc__, "parameters": _schema(model)}
    for name, (model, _) in TOOLS.items()
]


def _run(call: Any, found: Found) -> tuple[Any, bool]:
    """The tool's answer, and whether it went wrong. A mistake goes back to the model, which can then correct it."""
    if call.name not in TOOLS:
        return f"There is no tool called {call.name}", True
    model, tool = TOOLS[call.name]
    try:
        return tool(model.model_validate(call.arguments), found), False
    except LookAgain as e:
        return str(e), True
    except ValidationError as e:
        return [{"where": ".".join(map(str, p["loc"])), "problem": p["msg"]} for p in e.errors()[:20]], True
    except Exception:  # a bug in a tool must not lose the rest of the picture
        logger.exception("Tool %s failed", call.name)
        return "This tool isn't working right now. Carry on without it.", True


def _ask(client: Any, model: str, history: list[Any], seconds: float) -> Any:
    try:
        return client.interactions.create(
            model=model,
            store=False,  # otherwise Google keeps the picture for up to 55 days
            timeout=seconds,
            input=history,
            tools=DECLARED,
        )
    except Exception as e:  # the library keeps its error classes private, so go by the status code
        status = getattr(e, "status_code", None)
        logger.warning("%s failed: %s %s", model, type(e).__name__, status)  # not the message: it could repeat the key
        if status in (401, 403) or (status == 400 and "api key" in str(e).lower()):
            logger.error("Google refused GEMINI_API_KEY, so no screenshots can be read")
            raise KeyRefused("Screenshot upload isn't set up correctly on our side. You can log trades by hand.") from e
        if status == 429:
            raise ReadError("The screenshot reader is busy. Wait a minute, then try again.") from e
        if status == 400:
            raise ReadError("That file couldn't be opened. If it's a PDF with a password, upload a copy without one.") from e
        raise ReadError("The screenshot reader isn't available right now. Please try again later.") from e


@cache  # making one takes about a second, and reads can share it and its open connections
def _client(key: str) -> Any:
    # One attempt each: the fallback is the retry.
    once = types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1))
    return genai.Client(api_key=key, http_options=once)


def read_screenshot(data: bytes, key: str, client: Any = None) -> dict[str, Any]:
    client = client or _client(key)
    failed = ReadError()
    for model in SETTINGS.models:
        try:
            return _read(client, model, data)  # from the start: one model can't continue another's conversation
        except KeyRefused:
            raise  # the other models would refuse it too
        except ReadError as e:
            failed = e
    raise failed


def _read(client: Any, model: Model, data: bytes) -> dict[str, Any]:
    kind, mime = ("document", "application/pdf") if data.startswith(b"%PDF-") else ("image", "image/jpeg")
    file = {"type": kind, "data": base64.b64encode(data).decode(), "mime_type": mime}
    history: list[Any] = [{"type": "user_input", "content": [file, {"type": "text", "text": SETTINGS.prompt}]}]
    found = Found()
    deadline = time.monotonic() + model.seconds
    for _ in range(MAX_ROUNDS):
        left = deadline - time.monotonic()
        if left < 5:
            break
        steps = _ask(client, model.name, history, left).steps or []
        calls = [s for s in steps if s.type == "function_call"]
        if not calls:
            return found.result()
        history += [s.model_dump() for s in steps]  # nothing is stored at Google, so each round sends the whole conversation
        unfinished = all(call.name == "report_problem" for call in calls)  # the lines themselves are still to come
        for call in calls:
            result, wrong = _run(call, found)
            unfinished = unfinished or wrong or call.name == "find_symbol"
            text = {"type": "text", "text": json.dumps(result)}
            history.append(
                {"type": "function_result", "name": call.name, "call_id": call.id, "result": [text], "is_error": wrong}
            )
        if not unfinished:  # everything was handed over correctly: no need to pay for another round
            return found.result()
    if found.asked or found.problems:  # what it has so far is worth showing
        return found.result()
    raise ReadError("That file couldn't be read. Try a clearer one, or one with fewer lines.")
