"""Test oracle. Events are facts, indexed solely by their position in the input trace."""


class EvidenceHistory:
    def __init__(self):
        self.events = []

    def add(self, seq, action, *values):
        self.events.append((seq, action, values))

    def at(self, seq, ref, recipient):
        parents, activities, complete, withdrawn, receipts = {}, {}, set(), set(), []
        for when, action, values in self.events:
            if when > seq:
                continue
            if action == "publish":
                item, links, activity, certified = values
                parents[item] = set(links)
                if activity is not None:
                    activities[item] = activity
                    if certified:
                        complete.add(item)
            elif action == "withdraw":
                withdrawn.add(values[0])
            elif action == "receive" and values[:2] == (ref, recipient):
                receipts.append(values[2:])
        # Least fixed points from known acquisitions and from observed withdrawals.
        while True:
            roots = complete | {n for n, links in parents.items() if links & complete}
            revoked = withdrawn | {n for n, links in parents.items() if links & withdrawn}
            if (roots, revoked) == (complete, withdrawn):
                break
            complete, withdrawn = roots, revoked
        reached, todo = set(), [ref]
        while todo:
            current = todo.pop()
            if current not in reached:
                reached.add(current)
                todo.extend(parents.get(current, ()))
        status = "INELIGIBLE" if ref in withdrawn else "ELIGIBLE" if reached <= complete else "UNKNOWN"
        endorsed = "INELIGIBLE" if status == "ELIGIBLE" and not receipts else status
        return status, endorsed, {activities[r] for r in reached if r in activities}, set(receipts)
