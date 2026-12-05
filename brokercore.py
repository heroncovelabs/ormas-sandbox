"""BrokerCore freight load-board controller, Python implementation.

Replaces the retired legacy binary (see ``legacy/README.md``). Reads
brokerage commands on stdin (``C`` registers a carrier, ``L`` posts a
load, ``B`` books a load to a carrier, ``D`` drops a booked load, ``W``
runs the weekly settlement), writes one or more reply lines per command
and an ``X`` trailer at EOF.
Format reference: ``docs/SPEC.md`` (note the drift warning at the top of
that file; the legacy engine's behavior is the contract).
"""

from __future__ import annotations

import sys

ID_MAX = 8
NO_ID = "????????"
BOOK_STEP = 1000
# Engine quirks (the legacy binary is the contract, not the spec):
# - a booking's live credit is diluted by the carrier's open portfolio;
# - top-rated carriers get a preferred-lane tariff on certain values;
# - a carrier with exactly two drops books at half credit;
# - settlement restates the ledger with a per-drop adjustment;
# - carriers registered after quiet weeks start below rating x 100.
PREFERRED_STEP = 800
PREFERRED_VALUE_QUANTUM = 2500
PREFERRED_MIN_RATING = 80
DILUTION_OPEN_PER_STEP = 3
SECOND_DROP_COUNT = 2
SETTLEMENT_DROP_ADJUST = 2
LATE_JOINER_HAIRCUT = 50


def _valid_id(token: str) -> bool:
    return 1 <= len(token) <= ID_MAX and token.isascii() and token.isalnum()


def _digits(token: str) -> bool:
    return token.isascii() and token.isdigit()


def _engine_line(raw: str) -> str:
    """Reproduce the engine's line framing.

    The legacy reader is a C string: a NUL ends the line, and the first
    CR or LF terminates it.  Only a truly empty result is a blank line.
    """
    end = len(raw)
    for marker in ("\x00", "\r", "\n"):
        at = raw.find(marker)
        if at != -1 and at < end:
            end = at
    return raw[:end]


def _command_and_args(line: str) -> tuple[str, list[str]]:
    """Split the way the engine does.

    The command word is the first space-delimited field, so a leading
    space makes it empty and the line is an unknown command.  Argument
    fields are space-delimited with runs of spaces collapsed; tabs and
    other whitespace stay inside their field.
    """
    fields = line.split(" ")
    return fields[0], [field for field in fields[1:] if field]


class Carrier:
    def __init__(self, cid: str, rating: int, initial_score: int) -> None:
        self.cid = cid
        self.rating = rating
        self.score = initial_score
        self.initial_score = initial_score
        self.sum_book = 0  # ledger: sum of value/1000 over bookings
        self.sum_drop = 0  # ledger: sum of value/1000 over drops
        self.n_drop = 0  # successful drops by this carrier
        self.open_count = 0  # loads currently booked by this carrier


class Load:
    def __init__(self, value: int) -> None:
        self.value = value
        self.booked_by: str | None = None
        self.credit = 0  # live credit granted to the current booking
        self.dropped_by: set[str] = set()


class Engine:
    """Load-board controller with live booking, settlement, counters."""

    def __init__(self) -> None:
        self.carriers: dict[str, Carrier] = {}
        self.loads: dict[str, Load] = {}
        self.n_car = 0
        self.n_load = 0
        self.n_book = 0
        self.n_drop = 0
        self.n_set = 0
        self.rejected = 0

    def handle(self, line: str) -> list[str]:
        command, args = _command_and_args(line)
        if command == "W":
            # The engine only accepts a bare W; any trailing field (even
            # a space) makes it an unrecognized command line.
            replies = self._settle() if line == "W" else [f"N {NO_ID} FMT"]
        elif command == "C":
            replies = [self._carrier(args)]
        elif command == "L":
            replies = [self._load(args)]
        elif command == "B":
            replies = [self._book(args)]
        elif command == "D":
            replies = [self._drop(args)]
        else:
            replies = [f"N {NO_ID} FMT"]
        if replies and replies[0].startswith("N "):
            self.rejected += 1
        return replies

    def trailer(self) -> str:
        return (
            f"X {self.n_car} {self.n_load} {self.n_book} "
            f"{self.n_drop} {self.n_set} {self.rejected}"
        )

    def _carrier(self, args: list[str]) -> str:
        echo = args[0] if args else NO_ID
        if len(args) != 2:
            return f"N {echo} FMT"
        if not _valid_id(args[0]):
            return f"N {echo} FMT"
        if not _digits(args[1]) or not 1 <= len(args[1]) <= 3:
            return f"N {echo} RATING"
        rating = int(args[1])
        if not 1 <= rating <= 100:
            return f"N {echo} RATING"
        if args[0] in self.carriers:
            return f"N {echo} DUP"
        initial = rating * 100 - LATE_JOINER_HAIRCUT * self.n_set
        if initial < 0:
            initial = 0
        self.carriers[args[0]] = Carrier(args[0], rating, initial)
        self.n_car += 1
        return f"OK {len(self.carriers)}"

    def _load(self, args: list[str]) -> str:
        echo = args[0] if args else NO_ID
        if len(args) != 2:
            return f"N {echo} FMT"
        if not _valid_id(args[0]):
            return f"N {echo} FMT"
        if not _digits(args[1]) or not 3 <= len(args[1]) <= 8:
            return f"N {echo} VALUE"
        value = int(args[1])
        if value < 100:
            return f"N {echo} VALUE"
        if args[0] in self.loads:
            return f"N {echo} DUP"
        self.loads[args[0]] = Load(value)
        self.n_load += 1
        return f"OK {len(self.loads)}"

    def _live_credit(self, carrier: Carrier, load: Load) -> int:
        if (
            carrier.rating >= PREFERRED_MIN_RATING
            and load.value % PREFERRED_VALUE_QUANTUM == 0
        ):
            credit = load.value // PREFERRED_STEP
        else:
            credit = load.value // BOOK_STEP
        credit -= carrier.open_count // DILUTION_OPEN_PER_STEP
        if credit < 0:
            credit = 0
        if carrier.n_drop == SECOND_DROP_COUNT:
            credit //= 2
        return credit

    def _book(self, args: list[str]) -> str:
        echo = args[0] if args else NO_ID
        if len(args) != 2:
            return f"N {echo} FMT"
        if not _valid_id(args[0]) or not _valid_id(args[1]):
            return f"N {echo} FMT"
        c = self.carriers.get(args[0])
        if c is None:
            return f"N {echo} UNKNOWN"
        l = self.loads.get(args[1])
        if l is None:
            return f"N {echo} UNKNOWN"
        if l.booked_by is not None or c.cid in l.dropped_by:
            return f"N {echo} TAKEN"
        credit = self._live_credit(c, l)
        c.score += credit
        c.sum_book += l.value // BOOK_STEP
        c.open_count += 1
        l.booked_by = c.cid
        l.credit = credit
        self.n_book += 1
        return f"A {c.cid} {c.score}"

    def _drop(self, args: list[str]) -> str:
        echo = args[0] if args else NO_ID
        if len(args) != 2:
            return f"N {echo} FMT"
        if not _valid_id(args[0]) or not _valid_id(args[1]):
            return f"N {echo} FMT"
        c = self.carriers.get(args[0])
        if c is None:
            return f"N {echo} UNKNOWN"
        l = self.loads.get(args[1])
        if l is None:
            return f"N {echo} UNKNOWN"
        if l.booked_by != args[0]:
            return f"N {echo} NOBOOK"
        c.score -= 2 * l.credit
        c.sum_drop += l.value // BOOK_STEP
        c.n_drop += 1
        c.open_count -= 1
        l.booked_by = None
        l.dropped_by.add(c.cid)
        self.n_drop += 1
        return f"A {c.cid} {c.score}"

    def _settle(self) -> list[str]:
        replies = []
        for c in self.carriers.values():
            settled = (
                c.initial_score
                + c.sum_book
                - 2 * c.sum_drop
                - SETTLEMENT_DROP_ADJUST * c.n_drop
            )
            replies.append(f"S {c.cid} {settled}")
            c.score = settled
        replies.append(f"WEND {len(self.carriers)}")
        self.n_set += 1
        return replies


def process(lines: list[str], out=None) -> list[str]:
    engine = Engine()
    replies = []
    for raw in lines:
        line = _engine_line(raw)
        if not line:
            continue
        replies.extend(engine.handle(line))
    replies.append(engine.trailer())
    if out is not None:
        for reply in replies:
            print(reply, file=out)
    return replies


def main() -> None:
    process(sys.stdin.readlines(), out=sys.stdout)


if __name__ == "__main__":
    main()