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
        denom = sum(ratios)
        if denom == 0:
            raise ValueError("ratios must sum to a nonzero value")
        parts = []
        allocated = 0
        for i, r in enumerate(ratios):
            if i == len(ratios) - 1:
                cents = total.cents - allocated
            else:
                cents = (total.cents * r) // denom
                allocated += cents
            parts.append(Money(cents))
        return parts
