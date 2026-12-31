def save_order(database, order):
    """Return True after saving the order, propagating any write error."""
    database.save(order)
    return True
