from ledger.money import Money

class Ledger:
    def __init__(self):
        self._entries = []
    def credit(self, account: str, amount: Money):
        self._entries.append((account, amount.cents))
    def balance(self, account: str) -> Money:
        total = sum(c for a, c in self._entries if a == account)
        return Money(total)
    def allocate(self, total: Money, ratios):
        ratios = list(ratios)
        ratio_total = sum(ratios)
        if not ratio_total:
            return [Money(0) for _ in ratios]
        parts = []
        allocated = 0
        for r in ratios:
            cents = int(total.cents * r / ratio_total)
            parts.append(Money(cents))
            allocated += cents
        remainder = total.cents - allocated
        step = 1 if remainder > 0 else -1
        for i in range(abs(remainder)):
            index = i % len(parts)
            parts[index] = Money(parts[index].cents + step)
        return parts
