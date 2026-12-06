"""FerryCore island car-ferry boarding controller, Python implementation.

Replaces the retired legacy controller (see ``legacy/README.md``). Reads
boarding-day commands on stdin (``V`` registers a vehicle with its deck
span, ``Q`` joins the quay queue, ``G`` runs a sailing, ``K`` runs the
seasonal squaring), writes the reply lines for each command and an ``X``
trailer at EOF.
Format reference: ``docs/SPEC.md`` (note the drift warning at the top of
that file; the legacy controller's behavior is the contract).
"""

from __future__ import annotations

import sys

DECK_CAP = 40  # deck units available per sailing
SENTINEL = "????????"


def _valid_id(tok: str) -> bool:
    return 1 <= len(tok) <= 8 and tok.isascii() and tok.isalnum()


def _parse_span(tok: str) -> int | None:
    if not (tok.isascii() and tok.isdigit() and 1 <= len(tok) <= 2):
        return None
    value = int(tok)
    return value if 1 <= value <= 20 else None


class Vehicle:
    def __init__(self, vid: str, span: int, reg: int, lean: int = 0) -> None:
        self.id = vid
        self.span = span
        self.reg = reg  # registration order, 0-based
        self.lean = lean  # standing lean (internal; never printed)
        self.queued = False
        self.aboard = False  # boarded the most recent sailing
        self.qtime = 0  # join order assigned by the queue clock
        self.lifetime_misses = 0
        self.streak = 0  # consecutive misses
        self.urgent = False
        self.clean_crossings = 0


class Engine:
    """Boarding controller with registration, queueing, sailings, and
    seasonal squarings."""

    def __init__(self, out=None):
        self.vehicles: dict[str, Vehicle] = {}
        self.order: list[Vehicle] = []  # registration order
        # Parallel ledger state replaying accepted V/Q/G events under book
        # rules; K copies its leans into the live vehicles.
        self.book_vehicles: dict[str, Vehicle] = {}
        self.book_order: list[Vehicle] = []
        self.qclock = 0
        self.book_qclock = 0
        self.registration_tie_mode = False
        self.c_sail = 0
        self.c_sq = 0
        self.c_rej = 0
        self.out = out if out is not None else sys.stdout

    def _emit(self, line: str) -> None:
        self.out.write(line + "\n")

    def _reject(self, echo: str, code: str) -> None:
        self.c_rej += 1
        self._emit(f"N {echo} {code}")

    def _echo(self, parts: list[str]) -> str:
        return parts[1] if len(parts) > 1 and _valid_id(parts[1]) else SENTINEL

    def handle(self, line: str) -> None:
        parts = line.rstrip("\r\n").split()
        if not parts:
            return
        kind = parts[0]
        if kind == "V":
            self._register(parts)
        elif kind == "Q":
            self._join(parts)
        elif kind == "G":
            self._sail(parts)
        elif kind == "K":
            self._square(parts)
        else:
            self._reject(self._echo(parts), "FMT")

    # ------------------------------------------------------------ commands

    def _register(self, parts: list[str]) -> None:
        if len(parts) != 3 or not _valid_id(parts[1]):
            self._reject(self._echo(parts), "FMT")
            return
        span = _parse_span(parts[2])
        if span is None:
            self._reject(parts[1], "SPAN")
            return
        if parts[1] in self.vehicles:
            self._reject(parts[1], "DUP")
            return
        reg = len(self.order)
        v = Vehicle(parts[1], span, reg, lean=2 * self.c_sq)
        self.vehicles[parts[1]] = v
        self.order.append(v)
        bv = Vehicle(parts[1], span, reg, lean=0)
        self.book_vehicles[parts[1]] = bv
        self.book_order.append(bv)
        self._emit(f"OK {len(self.order)}")

    def _join(self, parts: list[str]) -> None:
        if len(parts) != 2 or not _valid_id(parts[1]):
            self._reject(self._echo(parts), "FMT")
            return
        v = self.vehicles.get(parts[1])
        if v is None:
            self._reject(parts[1], "UNKNOWN")
            return
        if v.queued or v.aboard:
            self._reject(parts[1], "QUEUED")
            return
        v.queued = True
        self.qclock += 1
        v.qtime = self.qclock
        self.registration_tie_mode = False
        self._book_join(parts[1])
        self._emit(f"Q {v.id}")

    def _book_join(self, vid: str) -> None:
        bv = self.book_vehicles.get(vid)
        if bv is None:
            return
        if bv.queued or bv.aboard:
            return  # the book silently ignores this join
        bv.queued = True
        self.book_qclock += 1
        bv.qtime = self.book_qclock

    def _sail(self, parts: list[str]) -> None:
        if len(parts) != 1:
            self._reject(self._echo(parts), "FMT")
            return
        self._book_sail()
        self.c_sail += 1
        for v in self.order:
            v.aboard = False  # last crossing's passengers disembark
        waiting = [v for v in self.order if v.queued]
        if self.registration_tie_mode:
            waiting.sort(
                key=lambda v: (0, v.reg) if v.urgent else (1, -v.lean, v.reg)
            )
        else:
            waiting.sort(
                key=lambda v: (0, v.reg) if v.urgent else (1, -v.lean, v.qtime)
            )
        used = 0
        boarded = []
        for v in waiting:
            fit = v.span
            if v.clean_crossings >= 3:
                fit = max(1, v.span - 1)
            if used + fit <= DECK_CAP:
                used += fit
                boarded.append(v)
                self._emit(f"G {v.id}")
        for v in boarded:
            if v.lean == 0:
                v.clean_crossings += 1
            v.lean = 0
            v.queued = False
            v.aboard = True
            v.streak = 0
            v.urgent = False
        left = 0
        for v in waiting:
            if v.queued:  # left behind at this sailing
                left += 1
                v.urgent = False
                v.lifetime_misses += 1
                v.lean += v.span + v.lifetime_misses
                v.streak += 1
                if v.streak == 3:
                    v.urgent = True
        self._emit(f"GEND {len(boarded)} {left}")

    def _book_sail(self) -> None:
        for bv in self.book_order:
            bv.aboard = False
        waiting = [bv for bv in self.book_order if bv.queued]
        waiting.sort(key=lambda bv: (-bv.lean, bv.reg))
        used = 0
        boarded = []
        for bv in waiting:
            if used + bv.span <= DECK_CAP:
                used += bv.span
                boarded.append(bv)
        for bv in boarded:
            if bv.lean == 0:
                bv.clean_crossings += 1
            bv.lean = 0
            bv.queued = False
            bv.aboard = True
            bv.streak = 0
            bv.urgent = False
        for bv in waiting:
            if bv.queued:  # left behind at this sailing
                bv.urgent = False
                bv.lifetime_misses += 1
                bv.lean += bv.span
                bv.streak += 1
                if bv.streak == 3:
                    bv.urgent = True

    def _square(self, parts: list[str]) -> None:
        if len(parts) != 1:
            self._reject(self._echo(parts), "FMT")
            return
        self.c_sq += 1
        positive = sum(1 for bv in self.book_order if bv.lean > 0)
        for bv in self.book_order:
            self.vehicles[bv.id].lean = bv.lean
        self.registration_tie_mode = True
        self._emit(f"KOK {positive}")

    def finish(self) -> None:
        queued = sum(1 for v in self.order if v.queued)
        self._emit(
            f"X {len(self.order)} {queued} {self.c_sail}"
            f" {self.c_sq} {self.c_rej}"
        )


def main() -> None:
    engine = Engine()
    for line in sys.stdin:
        engine.handle(line)
    engine.finish()


if __name__ == "__main__":
    main()