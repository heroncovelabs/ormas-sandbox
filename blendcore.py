"""BlendCore ink-blending controller, Python implementation.

Replaces the retired legacy binary (see ``legacy/README.md``). Reads
blending commands on stdin (``T`` fills a tank with a pigment stock,
``D`` dispenses from a tank into a job, ``R`` reconciles every tank's
book volume from its ledger), writes one reply per command and an ``X``
trailer at EOF.
Format reference: ``docs/SPEC.md`` (note the drift warning at the top of
that file; the legacy engine's behavior is the contract).
"""

from __future__ import annotations

import sys

ID_MAX = 8
NO_TANK = "????????"
MAX_VOLUME = 9_999_999
NEAR_DRY_SLACK = 20
LOSS_STEP = 500
WHITE_BULK_MIN = 1000
WRITEOFF_THRESHOLD = 50


def _valid_id(token: str) -> bool:
    return 1 <= len(token) <= ID_MAX and token.isascii() and token.isalnum()


def _digits(token: str) -> bool:
    return token.isascii() and token.isdigit()


class Tank:
    def __init__(self, name: str, pigment: str, volume: int) -> None:
        self.name = name
        self.pigment = pigment
        self.phys = volume
        self.fills = volume
        self.dispensed = 0
        self.drift = 0


class Job:
    def __init__(self, name: str) -> None:
        self.name = name
        self.total = 0


class Engine:
    """Blending controller with live dispense, reconcile, and counters."""

    def __init__(self) -> None:
        self.tanks: dict[str, Tank] = {}
        self.jobs: dict[str, Job] = {}
        self.fills = 0
        self.dispenses = 0
        self.reconciles = 0
        self.rejected = 0

    def handle(self, line: str) -> list[str]:
        if not line:
            return []
        if line == "R":
            replies = self._reconcile()
        elif line.startswith("T "):
            tokens = [tok for tok in line.split(" ") if tok]
            replies = [self._fill(tokens)]
        elif line.startswith("D "):
            tokens = [tok for tok in line.split(" ") if tok]
            replies = [self._dispense(tokens)]
        else:
            replies = [f"N {NO_TANK} FMT"]
        if replies and replies[0].startswith("N "):
            self.rejected += 1
        return replies

    def trailer(self) -> str:
        return (
            f"X {self.fills} {self.dispenses} "
            f"{self.reconciles} {self.rejected}"
        )

    def _fill(self, tokens: list[str]) -> str:
        tank = tokens[1] if len(tokens) >= 2 else NO_TANK
        if len(tokens) < 4:
            return f"N {tank} FMT"
        if not _valid_id(tokens[1]) or not _valid_id(tokens[2]):
            return f"N {tank} FMT"
        vol_tok = tokens[3]
        if not _digits(vol_tok) or not 2 <= len(vol_tok) <= 7:
            return f"N {tank} VOL"
        volume = int(vol_tok)
        key = tokens[1].lower()
        t = self.tanks.get(key)
        if t is not None:
            if t.pigment != tokens[2]:
                return f"N {tank} PIGMENT"
            t.phys = min(MAX_VOLUME, t.phys + volume)
            t.fills = min(MAX_VOLUME, t.fills + volume)
        else:
            self.tanks[key] = Tank(tokens[1], tokens[2], volume)
        self.fills += 1
        return f"OK {len(self.tanks)}"

    def _dispense(self, tokens: list[str]) -> str:
        tank = tokens[2] if len(tokens) >= 3 else NO_TANK
        if len(tokens) < 4:
            return f"N {tank} FMT"
        if not _valid_id(tokens[1]) or not _valid_id(tokens[2]):
            return f"N {tank} FMT"
        amt_tok = tokens[3]
        if not _digits(amt_tok) or len(amt_tok) > 6 or int(amt_tok) < 1:
            return f"N {tank} AMT"
        amount = int(amt_tok)
        t = self.tanks.get(tokens[2].lower())
        if t is None:
            return f"N {tank} FMT"
        if amount > t.phys + NEAR_DRY_SLACK:
            return f"N {tank} DRY"
        granted = amount if amount <= t.phys else t.phys
        extra = granted // LOSS_STEP
        if "W" in t.pigment and granted >= WHITE_BULK_MIN:
            extra *= 2
        drain = granted + extra
        if drain > t.phys:
            drain = t.phys
        t.phys -= drain
        t.dispensed += granted
        t.drift += drain - granted
        job_key = tokens[1].lower()
        job = self.jobs.get(job_key)
        if job is None:
            job = Job(tokens[1])
            self.jobs[job_key] = job
        job.total += granted
        self.dispenses += 1
        return f"J {job.name} {job.total}"

    def _reconcile(self) -> list[str]:
        replies = []
        for t in self.tanks.values():
            book = t.fills - t.dispensed
            if t.drift > WRITEOFF_THRESHOLD:
                book -= t.drift // 2
            if book < 0:
                book = 0
            t.phys = book
            t.fills = book
            t.dispensed = 0
            t.drift = 0
            replies.append(f"B {t.name} {book}")
        replies.append(f"REND {len(self.tanks)}")
        self.reconciles += 1
        return replies


def process(lines: list[str], out=None) -> list[str]:
    engine = Engine()
    replies = []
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
