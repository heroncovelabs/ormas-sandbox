"""DepotCore parcel-depot engine, Python implementation.

Replaces the retired legacy binary (see ``legacy/README.md``). One depot
session per process: commands on stdin, result lines on stdout, trailer
at end of input. Format reference: ``docs/SPEC.md`` (mind the drift
warning; the engine's behavior is the contract).
"""

from __future__ import annotations

import sys

BAY, SHELVED, OUT, LEDGE, GONE, WAIVED = 0, 1, 2, 3, 4, 5
CAP = 4
SHORT_AFTER = 3  # a lane that has run this many rounds sends one parcel fewer
LIFT_EVERY = 3  # every third parcel a sender lodges is lifted
LIFT = 15
NOTCH = 25  # an adjusted score landing on a multiple of NOTCH gains one more
SAG = 35  # per bounce
DRAG = 5  # per round the lane had run when the parcel was shelved
DISTRUST = 10  # parcels lodged by a sender with DISTRUST_AFTER bounces or more
DISTRUST_AFTER = 2


class Parcel:
    __slots__ = (
        "pid", "sender", "lane", "heft", "state", "stamp", "bounces", "lifted",
        "distrusted", "ledger_distrusted", "drag", "lodged_at",
    )

    def __init__(
        self, pid, sender, lane, heft, lifted, distrusted, ledger_distrusted,
        lodged_at,
    ):
        self.pid = pid
        self.sender = sender
        self.lane = lane
        self.heft = heft
        self.state = BAY
        self.stamp = 0
        self.bounces = 0
        self.lifted = lifted
        self.distrusted = distrusted
        self.ledger_distrusted = ledger_distrusted
        self.drag = 0
        self.lodged_at = lodged_at  # lane's departed rounds at lodge time

    def score(self):
        s = self.heft - SAG * self.bounces - DRAG * self.drag
        if self.lifted:
            s += LIFT
        if self.distrusted:
            s -= DISTRUST
        if s != self.heft and s % NOTCH == 0:
            s += 1
        return max(s, 1)


class Engine:
    def __init__(self, out=None):
        self.out = out if out is not None else sys.stdout
        self.senders: dict[str, bool] = {}  # registration order
        self.lane_order: list[str] = []
        self.shelves: dict[str, list[str]] = {}
        self.lane_rounds: dict[str, int] = {}  # VOID rounds included
        self.lane_runs: dict[str, int] = {}  # departed rounds only (ledgered)
        self.lodged_by: dict[str, int] = {}
        self.bounced_by: dict[str, int] = {}
        self.parcels: dict[str, Parcel] = {}
        self.bay: list[str] = []    # lodge order
        self.ledge: list[str] = []  # bounce order
        self.stamp_next = 1
        self.window: list[str] = []
        self.window_open = False
        self.window_bounced: set[str] = set()
        self.c_reg = 0
        self.c_lane = 0
        self.c_lodge = 0
        self.c_round = 0
        self.c_bounce = 0
        self.c_waive = 0
        self.c_square = 0

    def _emit(self, line):
        self.out.write(line + "\n")

    @staticmethod
    def _tok_ok(tok):
        return 1 <= len(tok) <= 8 and tok.isalnum()

    def _close_window(self):
        for pid in self.window:
            p = self.parcels[pid]
            if p.state == OUT:
                p.state = GONE
        self.window = []
        self.window_open = False
        self.window_bounced = set()

    def handle(self, line):
        parts = line.rstrip("\r\n").split()
        if not parts:
            return
        kind = parts[0]
        if kind == "REG":
            self._cmd_reg(parts)
        elif kind == "LANE":
            self._cmd_lane(parts)
        elif kind == "LODGE":
            self._cmd_lodge(parts)
        elif kind == "SHELVE":
            self._cmd_shelve(parts)
        elif kind == "ROUND":
            self._cmd_round(parts)
        elif kind == "BOUNCE":
            self._cmd_bounce(parts)
        elif kind == "WAIVE":
            self._cmd_waive(parts)
        elif kind == "SQUARE":
            self._cmd_square(parts)
        elif kind == "LIST":
            self._cmd_list(parts)
        elif kind == "HELD":
            self._cmd_held(parts)
        elif kind == "ROLL":
            self._cmd_roll(parts)
        else:
            self._emit(f"R {kind} FMT")

    def _cmd_reg(self, parts):
        if len(parts) != 2:
            self._emit("R REG FMT")
            return
        s = parts[1]
        if not self._tok_ok(s):
            self._emit(f"R {s} FMT")
            return
        if s in self.senders:
            self._emit(f"R {s} DUP")
            return
        self.senders[s] = True
        self.lodged_by[s] = 0
        self.bounced_by[s] = 0
        self.c_reg += 1
        self._emit(f"OK {s}")

    def _cmd_lane(self, parts):
        if len(parts) != 2:
            self._emit("R LANE FMT")
            return
        l = parts[1]
        if not self._tok_ok(l):
            self._emit(f"R {l} FMT")
            return
        if l in self.shelves:
            self._emit(f"R {l} DUP")
            return
        self.shelves[l] = []
        self.lane_rounds[l] = 0
        self.lane_runs[l] = 0
        self.lane_order.append(l)
        self.c_lane += 1
        self._emit(f"OK {l}")

    def _cmd_lodge(self, parts):
        if len(parts) != 5:
            self._emit("R LODGE FMT")
            return
        s, pid, l, htok = parts[1], parts[2], parts[3], parts[4]
        for tok in (s, pid, l):
            if not self._tok_ok(tok):
                self._emit(f"R {tok} FMT")
                return
        if not (htok.isdigit() and 1 <= len(htok) <= 3):
            self._emit(f"R {htok} HEFT")
            return
        heft = int(htok)
        if not 1 <= heft <= 999:
            self._emit(f"R {htok} HEFT")
            return
        if s not in self.senders:
            self._emit(f"R {s} WHO")
            return
        if l not in self.shelves:
            self._emit(f"R {l} DEST")
            return
        if pid in self.parcels:
            self._emit(f"R {pid} DUP")
            return
        self.lodged_by[s] += 1
        lifted = self.lodged_by[s] % LIFT_EVERY == 0
        distrusted = self.bounced_by[s] >= DISTRUST_AFTER
        bounced_parcels = sum(
            1 for q in self.parcels.values() if q.sender == s and q.bounces
        )
        # The ledger counts bounced parcels, not bounces; the square re-derives
        # distrust from that.
        ledger_distrusted = bounced_parcels >= DISTRUST_AFTER
        self.parcels[pid] = Parcel(
            pid, s, l, heft, lifted, distrusted, ledger_distrusted,
            self.lane_runs[l],
        )
        self.bay.append(pid)
        self.c_lodge += 1
        self._emit(f"OK {pid}")

    def _place(self, p):
        p.stamp = self.stamp_next
        self.stamp_next += 1
        p.drag = self.lane_rounds[p.lane]
        p.state = SHELVED
        self.shelves[p.lane].append(p.pid)
        self._emit(f"PUT {p.pid} {p.lane}")

    def _cmd_shelve(self, parts):
        if len(parts) != 1:
            self._emit("R SHELVE FMT")
            return
        arriving = [self.parcels[pid] for pid in self.ledge + self.bay]
        self.bay = []
        self.ledge = []
        for l in self.lane_order:
            for p in arriving:
                if p.lane == l:
                    self._place(p)
        self._emit(f"OK {len(arriving)}")

    def _cmd_round(self, parts):
        if len(parts) != 2:
            self._emit("R ROUND FMT")
            return
        l = parts[1]
        if not self._tok_ok(l):
            self._emit(f"R {l} FMT")
            return
        if l not in self.shelves:
            self._emit(f"R {l} DEST")
            return
        shelf = self.shelves[l]
        self.c_round += 1
        cap = self._capacity(l)
        self.lane_rounds[l] += 1
        if not shelf:
            self._emit(f"VOID {l}")
            return
        self._close_window()
        self.lane_runs[l] += 1
        manifest = []
        k = min(cap, len(shelf))
        for _ in range(k):
            best = None
            for pid in shelf:
                p = self.parcels[pid]
                if (
                    best is None
                    or p.score() > best.score()
                    or (p.score() == best.score() and p.stamp < best.stamp)
                ):
                    best = p
            shelf.remove(best.pid)
            best.state = OUT
            manifest.append(best.pid)
            self._emit(f"OUT {best.pid}")
        self.window = manifest
        self.window_open = True
        self.window_bounced = set()
        self._emit(f"RAN {l} {k}")

    def _capacity(self, lane):
        return CAP - 1 if self.lane_rounds[lane] >= SHORT_AFTER else CAP

    def _cmd_bounce(self, parts):
        if len(parts) != 2:
            self._emit("R BOUNCE FMT")
            return
        pid = parts[1]
        if not self._tok_ok(pid):
            self._emit(f"R {pid} FMT")
            return
        if (
            pid not in self.parcels
            or not self.window_open
            or pid not in self.window
            or pid in self.window_bounced
        ):
            self._emit(f"R {pid} STATE")
            return
        p = self.parcels[pid]
        self.window_bounced.add(pid)
        p.state = LEDGE
        p.bounces += 1
        self.bounced_by[p.sender] += 1
        self.ledge.append(pid)
        self.c_bounce += 1
        self._emit(f"OK {pid}")

    def _cmd_waive(self, parts):
        if len(parts) != 2:
            self._emit("R WAIVE FMT")
            return
        pid = parts[1]
        if not self._tok_ok(pid):
            self._emit(f"R {pid} FMT")
            return
        p = self.parcels.get(pid)
        if p is None or p.state not in (BAY, SHELVED):
            self._emit(f"R {pid} STATE")
            return
        if p.state == BAY:
            self.bay.remove(pid)
        else:
            self.shelves[p.lane].remove(pid)
        p.state = WAIVED
        self.c_waive += 1
        self._emit(f"OK {pid}")

    def _cmd_square(self, parts):
        if len(parts) != 1:
            self._emit("R SQUARE FMT")
            return
        self.c_square += 1
        # The recount replays the ledger: every lodged parcel that has not
        # departed is put back on its shelf, withdrawn ones included. The
        # ledger only records whether a parcel ever bounced, not how often,
        # and knows nothing of VOID rounds, so drag is re-derived from the
        # departed rounds each parcel was lodged behind.
        self._close_window()
        self.bay = []
        self.ledge = []
        for l in self.lane_order:
            self.shelves[l] = []
            self.lane_rounds[l] = self.lane_runs[l]
        for p in self.parcels.values():
            p.bounces = min(p.bounces, 1)
            p.distrusted = p.ledger_distrusted
            if p.state != GONE:
                p.state = SHELVED
                p.drag = p.lodged_at
                p.stamp = self.stamp_next
                self.stamp_next += 1
                self.shelves[p.lane].append(p.pid)
        for l in self.lane_order:
            names = " ".join(self.shelves[l])
            self._emit(f"SQ {l} {names}" if names else f"SQ {l}")
        self._emit(f"OK {len(self.lane_order)}")

    def _cmd_list(self, parts):
        if len(parts) != 2:
            self._emit("R LIST FMT")
            return
        l = parts[1]
        if not self._tok_ok(l):
            self._emit(f"R {l} FMT")
            return
        if l not in self.shelves:
            self._emit(f"R {l} DEST")
            return
        names = " ".join(self.shelves[l])
        self._emit(f"SHELF {l} {names}" if names else f"SHELF {l}")

    def _cmd_held(self, parts):
        if len(parts) != 2:
            self._emit("R HELD FMT")
            return
        s = parts[1]
        if not self._tok_ok(s):
            self._emit(f"R {s} FMT")
            return
        if s not in self.senders:
            self._emit(f"R {s} WHO")
            return
        held = [
            pid
            for l in self.lane_order
            for pid in self.shelves[l]
            if self.parcels[pid].sender == s
        ]
        joined = " ".join(held)
        self._emit(f"FOR {s} {joined}" if joined else f"FOR {s}")

    def _cmd_roll(self, parts):
        if len(parts) != 1:
            self._emit("R ROLL FMT")
            return
        snds = " ".join(self.senders)
        self._emit(f"SND {snds}" if snds else "SND")
        lns = " ".join(self.lane_order)
        self._emit(f"LNS {lns}" if lns else "LNS")

    def finish(self):
        self._emit(
            f"X {self.c_reg} {self.c_lane} {self.c_lodge}"
            f" {self.c_round} {self.c_bounce} {self.c_waive} {self.c_square}"
        )


def main():
    engine = Engine()
    for line in sys.stdin:
        engine.handle(line)
    engine.finish()


if __name__ == "__main__":
    main()
