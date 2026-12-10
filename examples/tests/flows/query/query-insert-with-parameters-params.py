import uuid


def on_message(msg, send):
    """The values of the query ($1, $2…), with a key of this run (the table keeps the rows of every run)."""
    key = f"run-{uuid.uuid4().hex[:12]}"
    msg["params"] = [key, 1.5, '2026-12-10T08:00:00Z', {'a': [1, 2]}]
    return msg
