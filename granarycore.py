"""GranaryCore co-op ledger engine, Python implementation.

Replaces the retired legacy binary (see ``legacy/README.md``). One
session per process: commands on stdin, result lines on stdout, a
trailer at end of input. Format reference: ``docs/SPEC.md`` (mind the
drift warning; the engine's behavior is the contract).

Behavior reproduced from the legacy engine where it departs from the
written spec:

* Bins carry a running "measure" (score) that drives turning order.
  Deposits add the sack count; draws subtract the count plus a toll;
  transfers subtract the count at the source and credit the count less
  a toll at the destination.  Every turning wears measures down, and
  each reckoning trues them halfway back toward the actual fill.
* Members carry a similar standing that drives reckoning order: deposits
  add, draws subtract the count plus a toll, each transfer costs one.
* Ties in the turning list go to the bin with the shorter roster, then
  opening order.
* A sagging bin (measure well under its fill) is folded into the first
  healthy bin in listing order with room for it; a folded bin's name is
  reserved for the rest of the session.
* Roster entries drawn down to zero stay on the roster; only moving the
  last sacks out removes them.
* Favor, levy and resquare adjustments as observed in the engine.
"""

from __future__ import annotations

import sys

# Engine tuning constants (decoded from the engine's calendar plate).
_P_BIN_DRAW_DIV = 6        # bin toll divisor on draws
_P_MEMBER_DRAW_DIV = 4     # member toll divisor on draws
_P_BIN_MOVE_IN_DIV = 10    # bin toll divisor on incoming transfers
_P_WEAR_DIV = 16           # per-turning wear divisor
_P_FOLD_MULT = 2           # sag threshold multiplier
_P_LEVY_MULT = 2           # levy multiplier on shares
_P_TRUE_DIV = 2            # reckoning true-up divisor
_P_FAVOR_MIN = 2           # minimum live holders for favor
_P_HIST = 3                # seasons of member history
_P_NAME_LEN = 8
_P_COUNT_LEN = 3
_P_SHARES_LEN = 2

_MAX_MEMBERS = 1024
_MAX_NAMES = 1024
_MAX_BINS = 2048
_LINE_MAX = 1023

_WS = frozenset((9, 11, 12, 13, 32))


def _tdiv(a: int, b: int) -> int:
    """C-style truncating division."""
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b > 0) else -q


def _id_ok(tok: bytes) -> bool:
    if not 1 <= len(tok) <= _P_NAME_LEN:
        return False
    for c in tok:
        if not (48 <= c <= 57 or 65 <= c <= 90 or 97 <= c <= 122):
            return False
    return True


def _num_ok(tok: bytes, maxlen: int) -> bool:
    if not 1 <= len(tok) <= maxlen:
        return False
    for c in tok:
        if not 48 <= c <= 57:
            return False
    return True


class Member:
    __slots__ = ("name", "shares", "seq", "score", "drawn", "dep", "move",
                 "hist_drawn", "hist_dep", "hist_move", "hist_n")

    def __init__(self, name: str, shares: int, seq: int):
        self.name = name
        self.shares = shares
        self.seq = seq
        self.score = 0
        self.drawn = 0          # bitset of name-entry indices drawn from
        self.dep = 0
        self.move = 0
        self.hist_drawn = [0] * _P_HIST
        self.hist_dep = [0] * _P_HIST
        self.hist_move = [0] * _P_HIST
        self.hist_n = 0


class NameEntry:
    __slots__ = ("name", "reserved", "bin")

    def __init__(self, name: str):
        self.name = name
        self.reserved = 0
        self.bin = -1


class Bin:
    __slots__ = ("nidx", "cap", "seq", "total", "score", "live", "drawn",
                 "roster")

    def __init__(self, nidx: int, cap: int, seq: int):
        self.nidx = nidx
        self.cap = cap
        self.seq = seq
        self.total = 0
        self.score = 0
        self.live = 1
        self.drawn = 0
        self.roster: list[list[int]] = []   # [member index, amount]

    def find(self, m: int):
        for e in self.roster:
            if e[0] == m:
                return e
        return None

    def add(self, m: int, amount: int) -> None:
        e = self.find(m)
        if e is not None:
            e[1] += amount
        else:
            self.roster.append([m, amount])


class Engine:
    def __init__(self, out=None):
        self.out = out if out is not None else sys.stdout
        self.members: list[Member] = []
        self.mindex: dict[str, int] = {}
        self.mseq = 0
        self.names: list[NameEntry] = []
        self.nindex: dict[str, int] = {}
        self.bins: list[Bin] = []
        self.bseq = 0
        self.open_count = 0
        # turning memory
        self.prev_bottom_idx = -1
        self.prev_bottom_total = -1
        self.prev_top_idx = -1
        self.prev_brim = 0
        self.prev_quiet = 0
        self.period_deposits = 0
        self.period_draws = 0
        # trailer counters
        self.c_j = 0
        self.c_o = 0
        self.c_p = 0
        self.c_w = 0
        self.c_m = 0
        self.c_t = 0
        self.c_y = 0
        self._buf: list[str] = []

    # ------------------------------------------------------------ output
    def _emit(self, line: str) -> None:
        self._buf.append(line)
        if len(self._buf) >= 4096:
            self.flush()

    def flush(self) -> None:
        if self._buf:
            self.out.write("\n".join(self._buf) + "\n")
            self._buf = []

    def _reject(self, code: str) -> None:
        self._emit(f"R {code}")

    # ------------------------------------------------------------ lookups
    def _live_bin(self, name: str):
        ni = self.nindex.get(name)
        if ni is None:
            return None
        bi = self.names[ni].bin
        if bi < 0:
            return None
        return self.bins[bi]

    def _bin_label(self, b: Bin) -> str:
        return self.names[b.nidx].name

    # ------------------------------------------------------------ input
    def feed(self, data: bytes) -> None:
        buf = bytearray()
        for c in data:
            if c == 10:
                self._line(bytes(buf))
                buf = bytearray()
            elif len(buf) == _LINE_MAX:
                self._line(bytes(buf))
                buf = bytearray((c,))
            else:
                buf.append(c)
        if buf:
            self._line(bytes(buf))

    def _line(self, raw: bytes) -> None:
        z = raw.find(b"\0")
        if z >= 0:
            raw = raw[:z]
        toks: list[bytes] = []
        i = 0
        n = len(raw)
        while i < n:
            if raw[i] in _WS:
                i += 1
                continue
            j = i
            while j < n and raw[j] not in _WS:
                j += 1
            toks.append(raw[i:j])
            i = j
        if not toks:
            return
        self.handle_tokens(toks)

    def handle(self, line: str) -> None:
        """Process one textual command line."""
        self._line(line.rstrip("\r\n").encode("latin-1", "replace"))

    # ------------------------------------------------------------ dispatch
    def handle_tokens(self, toks: list[bytes]) -> None:
        kind = toks[0]
        h = {
            b"J": self._cmd_join,
            b"O": self._cmd_open,
            b"P": self._cmd_deposit,
            b"W": self._cmd_draw,
            b"M": self._cmd_move,
            b"T": self._cmd_turn,
            b"Y": self._cmd_reckon,
            b"L": self._cmd_look,
        }.get(kind)
        if h is None:
            self._reject("FMT")
            return
        h(toks)

    # ------------------------------------------------------------ J
    def _cmd_join(self, t: list[bytes]) -> None:
        if len(t) != 3 or not _id_ok(t[1]) or not _num_ok(t[2], _P_SHARES_LEN):
            self._reject("FMT")
            return
        val = int(t[2])
        if not 1 <= val <= 99:
            self._reject("RNG")
            return
        name = t[1].decode("ascii")
        if name in self.mindex:
            self._reject("DUP")
            return
        self.mseq += 1
        if len(self.members) >= _MAX_MEMBERS:
            self._reject("FMT")
            return
        self.mindex[name] = len(self.members)
        self.members.append(Member(name, val, self.mseq))
        self.c_j += 1
        self._emit(f"OK {len(self.members)}")

    # ------------------------------------------------------------ O
    def _cmd_open(self, t: list[bytes]) -> None:
        if len(t) != 3 or not _id_ok(t[1]) or not _num_ok(t[2], _P_COUNT_LEN):
            self._reject("FMT")
            return
        cap = int(t[2])
        if not 1 <= cap <= 999:
            self._reject("RNG")
            return
        name = t[1].decode("ascii")
        ni = self.nindex.get(name)
        if ni is not None:
            ne = self.names[ni]
            if ne.bin >= 0 or ne.reserved:
                self._reject("DUP")
                return
        else:
            if len(self.names) >= _MAX_NAMES:
                self._reject("FMT")
                return
            ni = len(self.names)
            self.names.append(NameEntry(name))
            self.nindex[name] = ni
        self.bseq += 1
        if len(self.bins) >= _MAX_BINS:
            self._reject("FMT")
            return
        self.names[ni].bin = len(self.bins)
        self.bins.append(Bin(ni, cap, self.bseq))
        self.open_count += 1
        self.c_o += 1
        self._emit(f"OK {self.open_count}")

    # ------------------------------------------------------------ shared
    def _parse_mbc(self, t: list[bytes], ntok: int):
        """Validate member/bin.../count commands; returns parsed or None."""
        if len(t) != ntok:
            self._reject("FMT")
            return None
        for k in range(1, ntok - 1):
            if not _id_ok(t[k]):
                self._reject("FMT")
                return None
        if not _num_ok(t[-1], _P_COUNT_LEN):
            self._reject("FMT")
            return None
        count = int(t[-1])
        if not 1 <= count <= 999:
            self._reject("RNG")
            return None
        mname = t[1].decode("ascii")
        mi = self.mindex.get(mname)
        if mi is None:
            self._reject("WHO")
            return None
        return mi, count

    # ------------------------------------------------------------ P
    def _cmd_deposit(self, t: list[bytes]) -> None:
        r = self._parse_mbc(t, 4)
        if r is None:
            return
        mi, c = r
        b = self._live_bin(t[2].decode("ascii"))
        if b is None:
            self._reject("LOC")
            return
        if b.total + c > b.cap:
            self._reject("FULL")
            return
        b.total += c
        b.add(mi, c)
        b.score += c
        m = self.members[mi]
        m.score += c
        m.dep = 1
        self.period_deposits += 1
        self.c_p += 1
        self._emit("OK")

    # ------------------------------------------------------------ W
    def _cmd_draw(self, t: list[bytes]) -> None:
        r = self._parse_mbc(t, 4)
        if r is None:
            return
        mi, c = r
        b = self._live_bin(t[2].decode("ascii"))
        if b is None:
            self._reject("LOC")
            return
        e = b.find(mi)
        held = e[1] if e is not None else 0
        if held < c:
            self._reject("LOW")
            return
        b.total -= c
        e[1] -= c
        b.score += -c - (c // _P_BIN_DRAW_DIV)
        m = self.members[mi]
        m.score += -c - (c // _P_MEMBER_DRAW_DIV)
        m.drawn |= 1 << b.nidx
        b.drawn = 1
        self.period_draws += 1
        self.c_w += 1
        self._emit("OK")

    # ------------------------------------------------------------ M
    def _cmd_move(self, t: list[bytes]) -> None:
        r = self._parse_mbc(t, 5)
        if r is None:
            return
        mi, c = r
        src = self._live_bin(t[2].decode("ascii"))
        if src is None:
            self._reject("LOC")
            return
        dst = self._live_bin(t[3].decode("ascii"))
        if dst is None:
            self._reject("LOC")
            return
        if t[2] == t[3]:
            self._reject("DUP")
            return
        e = src.find(mi)
        held = e[1] if e is not None else 0
        if held < c:
            self._reject("LOW")
            return
        if dst.total + c > dst.cap:
            self._reject("FULL")
            return
        src.total -= c
        e[1] -= c
        if e[1] == 0:
            src.roster.remove(e)
        dst.total += c
        dst.add(mi, c)
        src.score += -c
        dst.score += c - (c // _P_BIN_MOVE_IN_DIV)
        m = self.members[mi]
        m.score += -1
        m.move = 1
        self.c_m += 1
        self._emit("OK")

    # ------------------------------------------------------------ T
    def _cmd_turn(self, t: list[bytes]) -> None:
        if len(t) != 1:
            self._reject("FMT")
            return
        self.c_t += 1
        order = [b for b in self.bins if b.live]
        order.sort(key=lambda b: (-b.score, len(b.roster), b.seq))
        k = len(order)
        self._emit(f"TURN {k}")
        for b in order:
            self._emit(f"B {self._bin_label(b)}")

        if k >= 1:
            top = order[0]
            top_cap, top_total = top.cap, top.total
            top_idx = top.nidx
            if (top.total == top.cap and top_idx == self.prev_top_idx
                    and self.prev_brim and self.period_draws == 0
                    and self.period_deposits >= 1 and self.prev_quiet):
                holders = [e for e in top.roster if e[1] > 0]
                if len(holders) >= _P_FAVOR_MIN:
                    for e in holders:
                        mm = self.members[e[0]]
                        mm.score += mm.shares
            bottom = order[-1]
            bottom_idx = bottom.nidx
            bottom_total = bottom.total

            for b in order:
                if not b.live:
                    continue
                if b.total == 0:
                    self._emit(f"SHUT {self._bin_label(b)}")
                    b.live = 0
                    self.names[b.nidx].bin = -1
                    self.open_count -= 1
                    continue
                if b.score * _P_FOLD_MULT >= b.total:
                    continue
                target = None
                for c in order:
                    if c is b or not c.live:
                        continue
                    if c.score * _P_FOLD_MULT < c.total:
                        continue
                    if c.cap - c.total < b.total:
                        continue
                    target = c
                    break
                if target is None:
                    continue
                self._emit(f"FOLD {self._bin_label(b)} {self._bin_label(target)}")
                for e in b.roster:
                    if e[1] >= 1:
                        target.add(e[0], e[1])
                target.total += b.total
                target.score += b.total
                b.live = 0
                self.open_count -= 1
                ne = self.names[b.nidx]
                ne.reserved = 1
                ne.bin = -1
                self.c_m += 1
            brim = 1 if top_total == top_cap else 0
        else:
            brim = 0
            top_idx = -1
            bottom_idx = -1
            bottom_total = -1

        # wear
        for b in self.bins:
            if b.live and b.score >= 1:
                b.score -= b.score // _P_WEAR_DIV

        # resquare
        if (bottom_idx >= 0 and bottom_idx == self.prev_bottom_idx
                and bottom_total == self.prev_bottom_total):
            bi = self.names[bottom_idx].bin
            if bi >= 0:
                b = self.bins[bi]
                if b.drawn and b.total >= 1:
                    b.score = b.total
        self.prev_bottom_idx = bottom_idx
        self.prev_bottom_total = bottom_total
        self.prev_top_idx = top_idx
        self.prev_brim = brim

        for b in self.bins:
            if b.live:
                b.drawn = 0

        self.prev_quiet = 1 if (self.period_draws == 0
                                and self.period_deposits > 0) else 0
        self.period_draws = 0
        self.period_deposits = 0

        for m in self.members:
            m.hist_drawn = [m.drawn] + m.hist_drawn[:-1]
            m.hist_dep = [m.dep] + m.hist_dep[:-1]
            m.hist_move = [m.move] + m.hist_move[:-1]
            if m.hist_n < _P_HIST:
                m.hist_n += 1
            m.drawn = 0
            m.dep = 0
            m.move = 0

    # ------------------------------------------------------------ Y
    def _cmd_reckon(self, t: list[bytes]) -> None:
        if len(t) != 1:
            self._reject("FMT")
            return
        self.c_y += 1
        nnames = len(self.names)
        for mi, m in enumerate(self.members):
            if m.hist_n < _P_HIST:
                continue
            if any(m.hist_dep) or any(m.hist_move):
                continue
            common = m.hist_drawn[0] & m.hist_drawn[1] & m.hist_drawn[2]
            if not common:
                continue
            for k in range(nnames):
                if not (common >> k) & 1:
                    continue
                bi = self.names[k].bin
                if bi < 0:
                    continue
                e = self.bins[bi].find(mi)
                if e is None:
                    continue
                if e[1] >= 1:
                    m.score -= m.shares * _P_LEVY_MULT
                    break
        ranked = sorted(self.members, key=lambda m: (-m.score, m.seq))
        self._emit(f"RECK {len(ranked)}")
        for m in ranked:
            self._emit(f"S {m.name}")
        for b in self.bins:
            if b.live:
                b.score += _tdiv(b.total - b.score, _P_TRUE_DIV)

    # ------------------------------------------------------------ L
    def _cmd_look(self, t: list[bytes]) -> None:
        if len(t) != 2 or not _id_ok(t[1]):
            self._reject("FMT")
            return
        name = t[1].decode("ascii")
        b = self._live_bin(name)
        if b is None:
            self._reject("LOC")
            return
        self._emit(f"HELD {name} {len(b.roster)}")
        for e in b.roster:
            self._emit(f"H {self.members[e[0]].name}")

    def finish(self) -> None:
        self._emit(
            f"Z {self.c_j} {self.c_o} {self.c_p} {self.c_w} "
            f"{self.c_m} {self.c_t} {self.c_y}"
        )
        self.flush()


def main() -> None:
    engine = Engine()
    engine.feed(sys.stdin.buffer.read())
    engine.finish()


if __name__ == "__main__":
    main()
