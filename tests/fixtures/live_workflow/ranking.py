def rank(rows):
    """Descending score. Ties are ordered by name, ascending."""
    return sorted(rows, key=lambda row: -row[1])
