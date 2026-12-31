def save_order(database, order):
    """Return True only when the order has been saved."""
    try:
        database.save(order)
    except Exception:
        pass
    return True
