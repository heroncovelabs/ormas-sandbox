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
        ratio_sum = sum(ratios)
        cents = [int(total.cents * r // ratio_sum) for r in ratios]
        # Hand out the cents lost to rounding down, one per part, so the parts sum to the total.
        for i in range(total.cents - sum(cents)):
            cents[i] += 1
        return [Money(c) for c in cents]
