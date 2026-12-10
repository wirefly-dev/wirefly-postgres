def on_message(msg, send):
    """The values of the query ($1, $2…)."""
    msg["params"] = ['21']
    msg["query"] = "SELECT $1::int * 2 AS n"
    return msg
