"""CostCore inventory cost-layer engine, Python implementation.

Replaces the retired legacy binary (see ``legacy/README.md``). One batch
per process: movement lines on stdin, result lines on stdout, trailer at
end of input. Format reference: ``docs/SPEC.md`` (mind the drift warning;
the engine's behavior is the contract).
"""

from __future__ import annotations

import sys

MAX_QTY = 999_999
MAX_COST = 9_999_999
QTY_DIGITS = len(str(MAX_QTY))
COST_DIGITS = len(str(MAX_COST))
COST_CAP = 9_000_000
UPLIFT_MIN_QTY = 100
LINE_CHUNK = 511  # legacy fgets buffer was 512 bytes including NUL

_ASCII_DIGITS = frozenset("0123456789")
_ASCII_ALNUM = frozenset(
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)
_ASCII_WHITESPACE = " \t\r\n\v\f"
_FIELD_WIDTHS = (7, 9, 7, 8)


def _count_tokens(line: str) -> int:
    """Count whitespace-delimited tokens (the engine's arity check)."""
    count = 0
    in_token = False
    for ch in line:
        if ch in _ASCII_WHITESPACE:
            in_token = False
        elif not in_token:
            count += 1
            in_token = True
    return count


def _scan_fields(line: str) -> list[str]:
    """Scan the legacy engine's fixed-width fields.

    The retired parser read kind/sku/qty/cost through width-limited string
    conversions, so a token longer than its field spills into the next one.
    """
    fields: list[str] = []
    i = 0
    length = len(line)
    for width in _FIELD_WIDTHS:
        while i < length and line[i] in _ASCII_WHITESPACE:
            i += 1
        if i >= length:
            break
        start = i
        while i < length and i - start < width and line[i] not in _ASCII_WHITESPACE:
            i += 1
        fields.append(line[start:i])
    return fields


def _is_uint(token: str, max_len: int) -> bool:
    return 1 <= len(token) <= max_len and all(ch in _ASCII_DIGITS for ch in token)


def _is_sku(token: str) -> bool:
    return 1 <= len(token) <= 8 and all(ch in _ASCII_ALNUM for ch in token)


class Engine:
    def __init__(self, out=None):
        # Per-SKU FIFO cost layers, keyed by canonical (upper-case) SKU:
        # sku -> list of [qty, unit_cost].
        self.layers: dict[str, list[list[int]]] = {}
        # First-seen valid spelling for each canonical SKU.
        self.display: dict[str, str] = {}
        self.count_rcpt = 0
        self.count_iss = 0
        self.count_rej = 0
        self.sum_cogs = 0
        self.out = out if out is not None else sys.stdout

    def _emit(self, line: str) -> None:
        self.out.write(line + "\n")

    def _reject(self, sku: str, code: str) -> None:
        """Reject using the spelling on the offending line."""
        self._emit(f"E {sku} {code}")
        self.count_rej += 1

    def _register(self, key: str, sku: str) -> None:
        if key not in self.display:
            self.display[key] = sku

    def _onhand(self, key: str) -> int:
        return sum(qty for qty, _cost in self.layers.get(key, []))

    def handle(self, line: str) -> None:
        raw = line.rstrip("\r\n")
        nul = raw.find("\x00")
        if nul >= 0:
            # Legacy C string handling stopped at the first NUL byte.
            raw = raw[:nul]
        if raw == "":
            return
        ntok = _count_tokens(raw)
        if ntok == 0:
            # A non-empty line with no tokens is a malformed movement.
            self._emit("E ???????? FMT")
            self.count_rej += 1
            return
        fields = _scan_fields(raw)
        kind = fields[0]
        sku = fields[1] if len(fields) > 1 else ""
        sku_ok = _is_sku(sku)
        need = 4 if kind == "R" else 3 if kind == "I" else 0
        if need == 0 or not sku_ok or ntok < need:
            self._emit(f"E {sku if sku_ok else '????????'} FMT")
            self.count_rej += 1
            return
        qty_tok = fields[2]
        if not _is_uint(qty_tok, QTY_DIGITS):
            self._reject(sku, "QTY")
            return
        qty = int(qty_tok)
        if qty == 0:
            # Valid zero-quantity movements vanish without a trace.
            return
        if kind == "R":
            cost_tok = fields[3]
            if not _is_uint(cost_tok, COST_DIGITS):
                self._reject(sku, "COST")
                return
            cost = min(int(cost_tok), COST_CAP)
            key = sku.upper()
            self._register(key, sku)
            stack = self.layers.setdefault(key, [])
            if stack and stack[-1][1] == cost:
                stack[-1][0] += qty
            else:
                stack.append([qty, cost])
            self._emit(f"A {self.display[key]} {self._onhand(key)}")
            self.count_rcpt += 1
            return
        # Issue. The engine's stock check and consumption both use the
        # quantity the layer algorithm can actually reach: everything except
        # the final layer when several layers exist, otherwise the sole layer.
        key = sku.upper()
        self._register(key, sku)
        stack = self.layers.get(key, [])
        total = sum(layer_qty for layer_qty, _cost in stack)
        if len(stack) > 1:
            available = total - stack[-1][0]
        else:
            available = total
        if qty > 2 * available:
            self._emit(f"E {self.display[key]} STOCK")
            self.count_rej += 1
            return
        consumed = min(qty, available)
        remaining = consumed
        cogs = 0
        for layer in stack:
            if remaining <= 0:
                break
            got = min(layer[0], remaining)
            cogs += got * layer[1]
            layer[0] -= got
            remaining -= got
        self.layers[key] = [layer for layer in stack if layer[0] > 0]
        onhand = total - consumed
        if onhand == 0 and consumed >= UPLIFT_MIN_QTY:
            # 2% shrinkage uplift, rounded half-up to whole cents.
            cogs = (cogs * 102 + 50) // 100
        self._emit(f"C {self.display[key]} {cogs} {onhand}")
        self.count_iss += 1
        self.sum_cogs += cogs

    def finish(self) -> None:
        self._emit(
            f"X {self.count_rcpt} {self.count_iss} {self.count_rej} {self.sum_cogs}"
        )


def main() -> None:
    engine = Engine()
    # The retired engine read with fgets(buf, 512), so an over-long input
    # line is processed as successive 511-byte chunks.
    stdin = getattr(sys.stdin, "buffer", None)
    if stdin is None:
        for line in sys.stdin:
            engine.handle(line)
    else:
        while True:
            chunk = stdin.readline(LINE_CHUNK)
            if not chunk:
                break
            engine.handle(chunk.decode("latin-1"))
    engine.finish()


if __name__ == "__main__":
    main()