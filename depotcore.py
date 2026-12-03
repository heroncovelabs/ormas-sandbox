"""DepotCore parcel-depot engine, pure-Python behavioral replacement.

One depot session per process: commands on stdin, result lines on stdout,
trailer at end of input.  The retired legacy engine's observable behavior
is the contract (see ``docs/SPEC.md`` for the stale written format).
"""

from __future__ import annotations

import sys

# Parcel states.
BAY, SHELVED, OUT, LEDGE, GONE = 0, 1, 2, 3, 4

# Behavioral constants (h[0..9] in the legacy image).
LIFT = 15
NOTCH = 10
WEAR_DRAG = 5
SAG = 40
STAMP_MOD = 25
CAP_NORMAL = 4
CAP_SHORT = 3
SHORT_AFTER = 3
NOTCH_MOD = 3
DISTRUST = 2

MAX_OUT = 0x1FFF


class FatalExit(Exception):
    def __init__(self, code: int):
        self.code = code


class Sender:
    __slots__ = ("name", "lodged", "wear")

    def __init__(self, name: bytes):
        self.name = name
        self.lodged = 0
        self.wear = 0


class Lane:
    __slots__ = ("name", "rounds", "shelf")

    def __init__(self, name: bytes):
        self.name = name
        self.rounds = 0
        self.shelf: list[int] = []


class Parcel:
    __slots__ = (
        "name", "sender", "lane", "heft", "state", "stamp", "order",
        "lift_on", "notch_on", "bounces", "last_bounce",
    )

    def __init__(self, name: bytes, sender: int, lane: int, heft: int):
        self.name = name
        self.sender = sender
        self.lane = lane
        self.heft = heft
        self.state = BAY
        self.stamp = 0
        self.order = 0
        self.lift_on = 0
        self.notch_on = 0
        self.bounces = 0
        self.last_bounce = 0


class Event:
    __slots__ = ("type", "serial", "arg1", "arg2", "out")

    def __init__(self, etype: int, serial: int, arg1: int, arg2: int):
        self.type = etype
        self.serial = serial
        self.arg1 = arg1
        self.arg2 = arg2
        self.out: list[int] = []


def round_stamp(x: int, y: int) -> int:
    """Legacy round_stamp/adj: clamp then bump multiples of 25."""
    if x <= 0:
        x = 1
    if x % STAMP_MOD == 0 and x != y:
        x += 1
    return x


def score(heft: int, lift_on: int, notch_on: int, rounds: int) -> int:
    x = heft
    if lift_on:
        x += LIFT
    if notch_on:
        x -= NOTCH
    if rounds > 0:
        x -= rounds * WEAR_DRAG
    return round_stamp(x, heft)


class Engine:
    def __init__(self, out=None):
        if out is None:
            out = getattr(sys.stdout, "buffer", sys.stdout)
        self.out = out

        self.senders: list[Sender] = []
        self.sender_lookup: dict[bytes, int] = {}
        self.lanes: list[Lane] = []
        self.lane_lookup: dict[bytes, int] = {}
        self.parcels: list[Parcel] = []
        self.parcel_lookup: dict[bytes, int] = {}

        self.ledger: list[Event] = []
        self.bay: list[int] = []
        self.ledge: list[int] = []

        self.window_active = 0
        self.window_count = 0
        self.window_flag = [0] * 8
        self.window_parcel = [0] * 8

        self.event_seq = 1
        self.shelve_seq = 1

        self.c_reg = 0
        self.c_lane = 0
        self.c_lodge = 0
        self.c_round = 0
        self.c_bounce = 0
        self.c_waive = 0
        self.c_square = 0

        self._out = bytearray()

    # ---- output buffering -------------------------------------------------
    def _out_reset(self):
        self._out.clear()

    def _out_puts(self, data: bytes):
        n = len(data)
        if len(self._out) + n + 2 > MAX_OUT:
            raise FatalExit(4)
        if self._out:
            self._out.append(0x20)
        self._out.extend(data)

    def _out_flush(self):
        self._out.append(0x0A)
        try:
            self.out.write(bytes(self._out))
        except TypeError:
            self.out.write(bytes(self._out).decode("latin-1"))

    def _emit2(self, a: bytes, b: bytes):
        self._out_reset()
        self._out_puts(a)
        self._out_puts(b)
        self._out_flush()

    def _emit3(self, a: bytes, b: bytes, c: bytes):
        self._out_reset()
        self._out_puts(a)
        self._out_puts(b)
        self._out_puts(c)
        self._out_flush()

    def _out_int(self, value: int):
        self._out_puts(str(value).encode("ascii"))

    def _err(self, arg: bytes, code: bytes):
        self._out_reset()
        self._out_puts(b"R")
        self._out_puts(arg)
        self._out_puts(code)
        self._out_flush()

    # ---- validation -------------------------------------------------------
    @staticmethod
    def _valid_name(tok: bytes) -> bool:
        return 1 <= len(tok) <= 8 and tok.isalnum()

    @staticmethod
    def _valid_heft(tok: bytes):
        if not (1 <= len(tok) <= 3):
            return None
        for c in tok:
            if c < 0x30 or c > 0x39:
                return None
        value = int(tok)
        if not 1 <= value <= 999:
            return None
        return value

    # ---- window -----------------------------------------------------------
    def _close_window(self):
        for i in range(self.window_count):
            p = self.parcels[self.window_parcel[i]]
            if p.state == OUT:
                p.state = GONE
        self.window_count = 0
        self.window_active = 0

    # ---- command implementations -----------------------------------------
    def _cmd_reg(self, t):
        name = t[1]
        if not self._valid_name(name):
            self._err(name, b"FMT")
            return
        if name in self.sender_lookup:
            self._err(name, b"DUP")
            return
        if len(self.senders) > 0xFFF:
            raise FatalExit(4)
        idx = len(self.senders)
        self.senders.append(Sender(name))
        self.sender_lookup[name] = idx
        self.c_reg += 1
        self._emit2(b"OK", name)

    def _cmd_lane(self, t):
        name = t[1]
        if not self._valid_name(name):
            self._err(name, b"FMT")
            return
        if name in self.lane_lookup:
            self._err(name, b"DUP")
            return
        if len(self.lanes) > 0xFFF:
            raise FatalExit(4)
        idx = len(self.lanes)
        self.lanes.append(Lane(name))
        self.lane_lookup[name] = idx
        self.c_lane += 1
        self._emit2(b"OK", name)

    def _cmd_lodge(self, t):
        for i in (1, 2, 3):
            if not self._valid_name(t[i]):
                self._err(t[i], b"FMT")
                return
        heft = self._valid_heft(t[4])
        if heft is None:
            self._err(t[4], b"HEFT")
            return
        si = self.sender_lookup.get(t[1], -1)
        if si < 0:
            self._err(t[1], b"WHO")
            return
        li = self.lane_lookup.get(t[3], -1)
        if li < 0:
            self._err(t[3], b"DEST")
            return
        if t[2] in self.parcel_lookup:
            self._err(t[2], b"DUP")
            return

        sender = self.senders[si]
        sender.lodged += 1
        if len(self.parcels) > 0x4E1F:
            raise FatalExit(4)

        pi = len(self.parcels)
        p = Parcel(t[2], si, li, heft)
        if sender.lodged % NOTCH_MOD == 0:
            p.lift_on = 1
        if sender.wear >= DISTRUST:
            p.notch_on = 1
        self.parcels.append(p)
        self.parcel_lookup[t[2]] = pi
        self.bay.append(pi)

        if len(self.ledger) > 0xEA5F:
            raise FatalExit(4)
        self.ledger.append(Event(0, self.event_seq, pi, li))
        self.event_seq += 1
        self.c_lodge += 1
        self._emit2(b"OK", t[2])

    def _cmd_shelve(self, t):
        ok = 0
        if self.ledge:
            for p_idx in self.ledge:
                p = self.parcels[p_idx]
                lane = self.lanes[p.lane]
                p.stamp = round_stamp(p.stamp - SAG, p.heft)
                p.state = SHELVED
                lane.shelf.append(p_idx)
                self._emit3(b"PUT", p.name, lane.name)
            ok = len(self.ledge)
        self.ledge = []

        for li, lane in enumerate(self.lanes):
            for bi in range(len(self.bay)):
                p_idx = self.bay[bi]
                p = self.parcels[p_idx]
                if p.lane != li:
                    continue
                p.stamp = score(p.heft, p.lift_on, p.notch_on, lane.rounds)
                p.order = self.shelve_seq
                self.shelve_seq += 1
                p.state = SHELVED
                lane.shelf.append(p_idx)
                self._emit3(b"PUT", p.name, lane.name)
                ok += 1
        self.bay = []
        self._emit2(b"OK", str(ok).encode("ascii"))

    def _cmd_round(self, t):
        name = t[1]
        if not self._valid_name(name):
            self._err(name, b"FMT")
            return
        li = self.lane_lookup.get(name, -1)
        if li < 0:
            self._err(name, b"DEST")
            return
        lane = self.lanes[li]
        self.c_round += 1

        if len(lane.shelf) == 0:
            lane.rounds += 1
            self._emit2(b"VOID", lane.name)
            return

        cap = CAP_NORMAL if lane.rounds < SHORT_AFTER else CAP_SHORT
        self._close_window()

        if len(self.ledger) > 0xEA5F:
            raise FatalExit(4)
        event = Event(1, self.event_seq, -1, li)
        self.event_seq += 1
        self.ledger.append(event)

        n = len(lane.shelf)
        if n > cap:
            n = cap
        for i in range(n):
            best = -1
            for p_idx in lane.shelf:
                if best < 0:
                    best = p_idx
                    continue
                cand = self.parcels[p_idx]
                cur = self.parcels[best]
                if cand.stamp > cur.stamp or (
                    cand.stamp == cur.stamp and cand.order < cur.order
                ):
                    best = p_idx
            lane.shelf.remove(best)
            p = self.parcels[best]
            p.state = OUT
            event.out.append(best)
            self.window_parcel[i] = best
            self.window_flag[i] = 0
            self._emit2(b"OUT", p.name)

        lane.rounds += 1
        self.window_count = n
        self.window_active = 1
        self._out_reset()
        self._out_puts(b"RAN")
        self._out_puts(lane.name)
        self._out_int(n)
        self._out_flush()

    def _cmd_bounce(self, t):
        name = t[1]
        if not self._valid_name(name):
            self._err(name, b"FMT")
            return
        p_idx = self.parcel_lookup.get(name, -1)
        if p_idx < 0:
            self._err(name, b"STATE")
            return
        if self.window_active == 0 or self.window_count <= 0:
            self._err(name, b"STATE")
            return
        idx = -1
        for i in range(self.window_count):
            if self.window_parcel[i] == p_idx:
                idx = i
        if idx < 0:
            self._err(name, b"STATE")
            return
        if self.window_flag[idx] != 0:
            self._err(name, b"STATE")
            return

        self.window_flag[idx] = 1
        p = self.parcels[p_idx]
        p.state = LEDGE
        p.bounces += 1
        p.last_bounce = self.event_seq
        self.event_seq += 1
        self.senders[p.sender].wear += 1
        self.ledge.append(p_idx)
        self.c_bounce += 1
        self._emit2(b"OK", p.name)

    def _cmd_waive(self, t):
        name = t[1]
        if not self._valid_name(name):
            self._err(name, b"FMT")
            return
        p_idx = self.parcel_lookup.get(name, -1)
        if p_idx < 0:
            self._err(name, b"STATE")
            return
        p = self.parcels[p_idx]
        if p.state > 1:
            self._err(name, b"STATE")
            return

        if p.state == BAY:
            cnt = len(self.bay)
            if cnt > 0:
                found = -1
                for i in range(cnt):
                    if self.bay[i] == p_idx:
                        found = i
                cnt -= 1
                if found < cnt:
                    for i in range(found, cnt):
                        self.bay[i] = self.bay[i + 1]
                del self.bay[cnt:]
            else:
                # Exact legacy quirk: 0 becomes -1.
                self.bay = []
        else:
            shelf = self.lanes[p.lane].shelf
            for i, val in enumerate(shelf):
                if val == p_idx:
                    del shelf[i]
                    break
        p.state = GONE
        self.c_waive += 1
        self._emit2(b"OK", p.name)

    def _cmd_square(self, t):
        self.c_square += 1
        self._close_window()

        # Synthetic BOUNCE events, one per parcel that ever bounced.
        syn = []
        for p_idx, p in enumerate(self.parcels):
            if p.last_bounce > 0:
                syn.append(Event(2, p.last_bounce, p_idx, p.lane))
        # Stable insertion sort by serial.
        for i in range(1, len(syn)):
            cur = syn[i]
            j = i - 1
            while j >= 0 and syn[j].serial > cur.serial:
                syn[j + 1] = syn[j]
                j -= 1
            syn[j + 1] = cur

        # Merge with the ledger; synthetic wins ties.
        replay = []
        i = j = 0
        while i < len(syn) and j < len(self.ledger):
            if self.ledger[j].serial >= syn[i].serial:
                replay.append(syn[i])
                i += 1
            else:
                replay.append(self.ledger[j])
                j += 1
        while j < len(self.ledger):
            replay.append(self.ledger[j])
            j += 1
        while i < len(syn):
            replay.append(syn[i])
            i += 1

        lane_n = len(self.lanes)
        sender_n = len(self.senders)
        replay_rounds = [0] * lane_n
        replay_shelves = [[] for _ in range(lane_n)]
        replay_lodged = [0] * sender_n
        replay_wear = [0] * sender_n
        replay_stamp = [0] * len(self.parcels)
        replay_order = [0] * len(self.parcels)
        replay_serial = 1

        for event in replay:
            if event.type == 0:
                p_idx = event.arg1
                p = self.parcels[p_idx]
                s = p.sender
                replay_lodged[s] += 1
                lift_on = 1 if replay_lodged[s] % NOTCH_MOD == 0 else 0
                notch_on = 1 if replay_wear[s] >= DISTRUST else 0
                replay_stamp[p_idx] = score(
                    p.heft, lift_on, notch_on, replay_rounds[p.lane]
                )
                replay_order[p_idx] = replay_serial
                replay_serial += 1
                replay_shelves[p.lane].append(p_idx)
            elif event.type == 1:
                li = event.arg2
                replay_rounds[li] += 1
                shelf = replay_shelves[li]
                for out_idx in event.out:
                    for k, val in enumerate(shelf):
                        if val == out_idx:
                            del shelf[k]
                            break
            else:
                p_idx = event.arg1
                p = self.parcels[p_idx]
                replay_wear[p.sender] += 1
                replay_stamp[p_idx] = round_stamp(
                    replay_stamp[p_idx] - SAG, p.heft
                )
                replay_order[p_idx] = replay_serial
                replay_serial += 1
                shelf = replay_shelves[p.lane]
                for k, val in enumerate(shelf):
                    if val == p_idx:
                        del shelf[k]
                        break
                shelf.append(p_idx)

        for p in self.parcels:
            if p.state == BAY or p.state == OUT or p.state == LEDGE:
                p.state = GONE

        for li, lane in enumerate(self.lanes):
            lane.shelf = []
            for p_idx in replay_shelves[li]:
                lane.shelf.append(p_idx)
                p = self.parcels[p_idx]
                p.state = SHELVED
                p.stamp = replay_stamp[p_idx]
                p.order = replay_order[p_idx]
            lane.rounds = replay_rounds[li]
            replay_shelves[li] = []

        self.bay = []
        self.ledge = []

        for lane in self.lanes:
            self._out_reset()
            self._out_puts(b"SQ")
            self._out_puts(lane.name)
            for p_idx in lane.shelf:
                self._out_puts(self.parcels[p_idx].name)
            self._out_flush()
        self._emit2(b"OK", str(lane_n).encode("ascii"))

    def _cmd_list(self, t):
        name = t[1]
        if not self._valid_name(name):
            self._err(name, b"FMT")
            return
        li = self.lane_lookup.get(name, -1)
        if li < 0:
            self._err(name, b"DEST")
            return
        lane = self.lanes[li]
        self._out_reset()
        self._out_puts(b"SHELF")
        self._out_puts(lane.name)
        for p_idx in lane.shelf:
            self._out_puts(self.parcels[p_idx].name)
        self._out_flush()

    def _cmd_held(self, t):
        name = t[1]
        if not self._valid_name(name):
            self._err(name, b"FMT")
            return
        si = self.sender_lookup.get(name, -1)
        if si < 0:
            self._err(name, b"WHO")
            return
        self._out_reset()
        self._out_puts(b"FOR")
        self._out_puts(self.senders[si].name)
        for lane in self.lanes:
            for p_idx in lane.shelf:
                p = self.parcels[p_idx]
                if p.sender == si:
                    self._out_puts(p.name)
        self._out_flush()

    def _cmd_roll(self, t):
        self._out_reset()
        self._out_puts(b"SND")
        for sender in self.senders:
            self._out_puts(sender.name)
        self._out_flush()
        self._out_reset()
        self._out_puts(b"LNS")
        for lane in self.lanes:
            self._out_puts(lane.name)
        self._out_flush()

    # ---- parsing / dispatch ----------------------------------------------
    COMMANDS = {
        b"REG": (2, "_cmd_reg"),
        b"LANE": (2, "_cmd_lane"),
        b"LODGE": (5, "_cmd_lodge"),
        b"SHELVE": (1, "_cmd_shelve"),
        b"ROUND": (2, "_cmd_round"),
        b"BOUNCE": (2, "_cmd_bounce"),
        b"WAIVE": (2, "_cmd_waive"),
        b"SQUARE": (1, "_cmd_square"),
        b"LIST": (2, "_cmd_list"),
        b"HELD": (2, "_cmd_held"),
        b"ROLL": (1, "_cmd_roll"),
    }

    def _dispatch_line(self, content: bytes):
        toks = []
        argc = 0
        i = 0
        length = len(content)
        while True:
            while i < length and (content[i] == 0x20 or content[i] == 0x09):
                i += 1
            if i >= length:
                break
            j = i
            while j < length and content[j] != 0x20 and content[j] != 0x09:
                j += 1
            if argc <= 15:
                toks.append(content[i:j])
            argc += 1
            i = j
        if argc == 0:
            return

        entry = self.COMMANDS.get(toks[0])
        if entry is None:
            self._err(toks[0], b"FMT")
            return
        expected, method_name = entry
        if argc != expected:
            self._err(toks[0], b"FMT")
            return
        getattr(self, method_name)(toks)

    def run(self, data: bytes):
        """Process a whole stdin byte stream with fgets(2048) semantics."""
        i = 0
        total = len(data)
        while i < total:
            end = min(total, i + 2047)
            nl = data.find(b"\n", i, end)
            if nl >= 0:
                chunk = data[i:nl + 1]
                i = nl + 1
            else:
                chunk = data[i:end]
                i = end

            nul = chunk.find(b"\x00")
            length = nul if nul >= 0 else len(chunk)
            toolong = length == 2047 and chunk[2046] != 0x0A

            content = chunk[:length]
            cut = len(content)
            for ch in (0x0D, 0x0A):
                pos = content.find(bytes((ch,)))
                if 0 <= pos < cut:
                    cut = pos
            content = content[:cut]

            if content:
                self._dispatch_line(content)

            if toolong:
                nl = data.find(b"\n", i)
                i = total if nl < 0 else nl + 1

    def finish(self):
        self._out_reset()
        self._out_puts(b"X")
        self._out_int(self.c_reg)
        self._out_int(self.c_lane)
        self._out_int(self.c_lodge)
        self._out_int(self.c_round)
        self._out_int(self.c_bounce)
        self._out_int(self.c_waive)
        self._out_int(self.c_square)
        self._out_flush()


def main():
    engine = Engine()
    try:
        engine.run(sys.stdin.buffer.read())
        engine.finish()
    except FatalExit as exc:
        try:
            sys.stdout.buffer.flush()
        except Exception:
            pass
        raise SystemExit(exc.code)


if __name__ == "__main__":
    main()