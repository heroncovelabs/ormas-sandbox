"""FoldCore imposition engine, Python implementation.

Replaces the retired legacy binary (see ``legacy/README.md``). Reads
imposition commands on stdin (``P`` appends a page, ``I`` inserts a page
after an anchor, ``G`` imposes the document onto sheets), writes one
reply (or sheet block) per command and an ``X`` trailer at EOF.
Format reference: ``docs/SPEC.md`` (note the drift warning at the top of
that file; the legacy engine's behavior is the contract).
"""

from __future__ import annotations

import sys

ID_MAX = 8
SIG_PAGES = 8
# Documented fold: signature pages p1..p8 land on sheets
# (p8,p1,p2,p7) and (p6,p3,p4,p5); 0-based slot indices below.
FOLD = ((7, 0, 1, 6), (5, 2, 3, 4))
# Undocumented fold the engine uses for signatures it re-imposes after an
# interior insert: (p8,p7,p1,p2) and (p6,p5,p3,p4).
PATCH_FOLD = ((7, 6, 0, 1), (5, 4, 2, 3))
# A final signature holding exactly this many pages gets this many blank
# slots ahead of them (the engine's "phantom" leaves).
PHANTOM_PAGES = 2


def _valid_id(token: str) -> bool:
    return 1 <= len(token) <= ID_MAX and token.isascii() and token.isalnum()


class Engine:
    """Imposition engine with append/insert, sheet cache, and counters."""

    def __init__(self) -> None:
        self.doc: list[str] = []  # page ids in document order
        self.keys: list[str] = []  # case-folded ids, parallel to doc
        self.pages = 0
        self.inserts = 0
        self.imposes = 0
        self.rejected = 0
        self.imposed = False  # a G has been issued this session
        # Lowest signature touched by any edit since the last G.
        self.dirty_sig: int | None = None
        # An interior insert (not after the last page) since the last G.
        self.interior = False
        # Signatures from this index on are imposed with PATCH_FOLD.
        self.patch_from: int | None = None

    def handle(self, line: str) -> list[str]:
        if line == "G" or line.startswith("G "):
            return self._impose()
        if line == "P" or line.startswith("P "):
            return [self._page(line.split())]
        if line == "I" or line.startswith("I "):
            return [self._insert(line.split())]
        return [self._reject("????????", "FMT")]

    def trailer(self) -> str:
        return f"X {self.pages} {self.inserts} {self.imposes} {self.rejected}"

    def _reject(self, page: str, code: str) -> str:
        self.rejected += 1
        return f"N {page} {code}"

    # The engine ignores tokens past the ones a command uses and compares
    # page ids case-insensitively (sheets still echo ids as given).

    def _page(self, tokens: list[str]) -> str:
        if len(tokens) < 2:
            return self._reject("????????", "FMT")
        page = tokens[1]
        if not _valid_id(page):
            return self._reject("????????", "FMT")
        if page.lower() in self.keys:
            return self._reject(page, "DUP")
        self._touch(len(self.doc))
        self.doc.append(page)
        self.keys.append(page.lower())
        self.pages += 1
        return f"OK {len(self.doc)}"

    def _insert(self, tokens: list[str]) -> str:
        if len(tokens) < 3:
            return self._reject("????????", "FMT")
        page, anchor = tokens[1], tokens[2]
        if not _valid_id(page):
            return self._reject("????????", "FMT")
        front = anchor == "0"  # '0' is always the document front
        if not front and not _valid_id(anchor):
            return self._reject(page, "FMT")
        if front:
            ai = -1
        elif anchor.lower() in self.keys:
            ai = self.keys.index(anchor.lower())
        else:
            return self._reject(page, "WHERE")
        if page.lower() in self.keys:
            return self._reject(page, "DUP")
        pos = ai + 1
        # Inserting after the last page behaves like an append.
        if self.imposed and (front or pos < len(self.doc)):
            self.interior = True
        self._touch(pos)
        self.doc.insert(pos, page)
        self.keys.insert(pos, page.lower())
        self.inserts += 1
        return f"OK {len(self.doc)}"

    def _touch(self, pos: int) -> None:
        sig = pos // SIG_PAGES
        if self.dirty_sig is None or sig < self.dirty_sig:
            self.dirty_sig = sig

    def _fold_sig(self, s: int, nsigs: int) -> list[tuple[str, ...]]:
        base = s * SIG_PAGES
        ent = self.doc[base : base + SIG_PAGES]
        if s == nsigs - 1 and len(ent) == PHANTOM_PAGES:
            ent = ["-"] * PHANTOM_PAGES + ent
        ent += ["-"] * (SIG_PAGES - len(ent))
        patched = self.patch_from is not None and s >= self.patch_from
        fold = PATCH_FOLD if patched else FOLD
        return [tuple(ent[i] for i in half) for half in fold]

    def _impose(self) -> list[str]:
        # The engine persists its imposition. After an interior insert it
        # re-imposes from the lowest signature edited since the last G on
        # with PATCH_FOLD, keeping earlier signatures as they were; edits
        # that only add pages at the tail re-impose the whole job fresh.
        if self.interior:
            if self.patch_from is None or self.dirty_sig < self.patch_from:
                self.patch_from = self.dirty_sig
        elif self.dirty_sig is not None:
            self.patch_from = None
        self.imposed = True
        self.interior = False
        self.dirty_sig = None
        nsigs = (len(self.doc) + SIG_PAGES - 1) // SIG_PAGES
        sheets: list[tuple[str, ...]] = []
        for s in range(nsigs):
            sheets.extend(self._fold_sig(s, nsigs))
        self.imposes += 1
        out = [f"SHEET {a} {b} {c} {d}" for a, b, c, d in sheets]
        out.append(f"GEND {len(sheets)}")
        return out


def process(lines: list[str], out=None) -> list[str]:
    engine = Engine()
    replies: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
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
