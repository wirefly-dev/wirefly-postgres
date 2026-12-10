def on_message(msg, send):
    """The values of the query ($1, $2…)."""
    msg["params"] = []
    return msg
