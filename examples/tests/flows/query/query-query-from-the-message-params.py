import uuid


def on_message(msg, send):
    """The values of the query ($1, $2…), with a key of this run (the table keeps the rows of every run)."""
    key = f"run-{uuid.uuid4().hex[:12]}"
    msg["params"] = ['21']
    msg["query"] = "SELECT $1::int * 2 AS n"
    return msg
