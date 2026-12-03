"""The category hierarchy, held in memory.

A user has a few dozen categories, so one query loads them all and everything else (paths,
descendants, depth-first order, roll-ups) is plain Python. That avoids a query per row.
"""
from collections import defaultdict

from .models import Category

SEPARATOR = ' › '


class Tree:
    def __init__(self, categories):
        categories = list(categories)
        self.by_id = {c.pk: c for c in categories}
        self.children = defaultdict(list)
        for category in sorted(categories, key=lambda c: c.name.casefold()):
            self.children[category.parent_id].append(category)

    @classmethod
    def for_owner(cls, owner):
        return cls(Category.objects.filter(owner=owner).select_related('linked_account'))

    def roots(self):
        return self.children[None]

    def walk(self, roots=None, depth=0):
        """Yield (category, depth) depth-first, siblings in alphabetical order."""
        for category in self.roots() if roots is None else roots:
            yield category, depth
            yield from self.walk(self.children[category.pk], depth + 1)

    def path(self, category):
        names = []
        while category is not None:
            names.append(category.name)
            category = self.by_id.get(category.parent_id)
        return SEPARATOR.join(reversed(names))

    def subtree_ids(self, pk):
        """The category's id and the ids of everything below it."""
        found, stack = set(), [pk]
        while stack:
            current = stack.pop()
            found.add(current)
            stack.extend(child.pk for child in self.children[current])
        return found

    def options(self, exclude_ids=()):
        """[(id, 'Parent › Child')] in tree order, for drop-downs."""
        return [(c.pk, self.path(c)) for c, _ in self.walk() if c.pk not in exclude_ids]
