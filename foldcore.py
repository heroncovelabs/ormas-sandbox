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
# Patch re-imposition fold used when incrementally patching after an insert:
# signature pages p1..p8 land on (p8,p7,p1,p2) and (p6,p5,p3,p4).
PATCH_FOLD = ((7, 6, 0, 1), (5, 4, 2, 3))


def _valid_id(token: str) -> bool:
    return 1 <= len(token) <= ID_MAX and token.isascii() and token.isalnum()


class Engine:
    """Imposition engine with append/insert, sheet cache, and counters."""

    def __init__(self) -> None:
        self.doc: list[str] = []  # page ids in document order
        self.doc_lower: list[str] = []  # lowercased page ids in document order
        self.seen: set[str] = set()  # lowercased page ids for case-insensitive lookup
        self.sheets: list[tuple[str, ...]] = []  # cached imposed sheets (2 per sig)
        self.imposed = False
        self.dirty = False
        self.dirty_from = 0
        self.had_insert = False
        self.pages = 0
        self.inserts = 0
        self.imposes = 0
        self.rejected = 0

    def handle(self, line: str) -> list[str]:
        if line == "G" or line.startswith("G "):
            return self._impose()
        if line == "P" or line.startswith("P "):
            return [self._page([t for t in line.split(" ") if t])]
        if line == "I" or line.startswith("I "):
            return [self._insert([t for t in line.split(" ") if t])]
        return [self._reject("????????", "FMT")]

    def trailer(self) -> str:
        return f"X {self.pages} {self.inserts} {self.imposes} {self.rejected}"

    def _reject(self, page: str, code: str) -> str:
        self.rejected += 1
        return f"N {page} {code}"

    def _page(self, tokens: list[str]) -> str:
        if len(tokens) < 2:
            return self._reject("????????", "FMT")
        page = tokens[1]
        if not _valid_id(page):
            return self._reject("????????", "FMT")
        key = page.lower()
        if key in self.seen:
            return self._reject(page, "DUP")
        pos = len(self.doc)
        self.doc.append(page)
        self.doc_lower.append(key)
        self.seen.add(key)
        self.dirty = True
        sig = pos // SIG_PAGES
        if sig < self.dirty_from:
            self.dirty_from = sig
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
        else:
            akey = anchor.lower()
            if akey not in self.seen:
                return self._reject(page, "WHERE")
            ai = self.doc_lower.index(akey)
        key = page.lower()
        if key in self.seen:
            return self._reject(page, "DUP")
        after_last = (not front) and (ai == len(self.doc) - 1)
        pos = ai + 1
        self.doc.insert(pos, page)
        self.doc_lower.insert(pos, key)
        self.seen.add(key)
        self.dirty = True
        sig = pos // SIG_PAGES
        if sig < self.dirty_from:
            self.dirty_from = sig
        if not after_last:
            self.had_insert = True
        self.inserts += 1
        return f"OK {len(self.doc)}"

    def _fold_sig(
        self, s: int, nsigs: int, fold: tuple[tuple[int, ...], ...]
    ) -> list[tuple[str, ...]]:
        base = s * SIG_PAGES
        rem = len(self.doc) - base
        if s == nsigs - 1 and rem == 2:
            ent = ["-", "-", self.doc[base], self.doc[base + 1], "-", "-", "-", "-"]
        else:
            ent = [
                self.doc[base + i] if base + i < len(self.doc) else "-"
                for i in range(SIG_PAGES)
            ]
        return [tuple(ent[i] for i in half) for half in fold]

    def _impose(self) -> list[str]:
        nsigs = (len(self.doc) + SIG_PAGES - 1) // SIG_PAGES
        if not self.imposed:
            sheets: list[tuple[str, ...]] = []
            for s in range(nsigs):
                sheets.extend(self._fold_sig(s, nsigs, FOLD))
            self.sheets = sheets
            self.imposed = True
            self.dirty = False
            self.had_insert = False
            self.dirty_from = nsigs
        elif self.dirty:
            if self.had_insert:
                start = min(self.dirty_from, nsigs)
                sheets = list(self.sheets[: start * 2])
                for s in range(start, nsigs):
                    sheets.extend(self._fold_sig(s, nsigs, PATCH_FOLD))
                self.sheets = sheets
            else:
                sheets = []
                for s in range(nsigs):
                    sheets.extend(self._fold_sig(s, nsigs, FOLD))
                self.sheets = sheets
            self.dirty = False
            self.had_insert = False
            self.dirty_from = nsigs
        self.imposes += 1
        out = [f"SHEET {a} {b} {c} {d}" for a, b, c, d in self.sheets]
        out.append(f"GEND {len(self.sheets)}")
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
