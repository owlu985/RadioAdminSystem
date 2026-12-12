"""Historical show and host labels used to find recordings."""
from app.models import DJ, Show


def name_key(name):
    return " ".join((name or "").replace("_", " ").casefold().split())


def merge_aliases(text, current, previous=None):
    aliases = {}
    for name in [*(text or "").splitlines(), previous or ""]:
        name = name.strip()
        key = name_key(name)
        if key and key != name_key(current):
            aliases.setdefault(key, name)
    return "\n".join(aliases.values()) or None


def show_title(show):
    from app.utils import show_display_title
    return show_display_title(show)


def dj_name(dj):
    return f"{dj.first_name} {dj.last_name}".strip()


def identity_index(records, label):
    """Only map an old name when it has a single current label."""
    current = {name_key(label(record)) for record in records}
    candidates = {}
    for record in records:
        target = name_key(label(record))
        for alias in (record.aliases or "").splitlines():
            key = name_key(alias)
            if key and key not in current:
                candidates.setdefault(key, set()).add(target)
    return {key: next(iter(targets)) for key, targets in candidates.items() if len(targets) == 1}


def recording_aliases():
    return identity_index(Show.query.all(), show_title), identity_index(DJ.query.all(), dj_name)


def matches_label(stored, requested, aliases):
    stored, requested = name_key(stored), name_key(requested)
    return aliases.get(stored, stored) == aliases.get(requested, requested)


def filter_labels(labels, records, label):
    records = list(records)
    current = {name_key(label(record)): label(record) for record in records}
    aliases = identity_index(records, label)
    return sorted({current[aliases[name_key(value)]] if name_key(value) in aliases else value
                   for value in labels}, key=str.casefold)
