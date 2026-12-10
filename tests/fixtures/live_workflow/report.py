import json


def clipped_total(scores):
    """Clamp scores at zero, then sum."""
    return sum(max(0, score) for score in scores)


def load_options(text):
    obj = json.loads(text)
    return {"separator": obj.get("separator", ",")}


def render(rows, options):
    sep = options["separator"]
    return "\n".join([sep.join(["name", "score"])] + [
        sep.join([name, str(score)]) for name, score in rows
    ])
