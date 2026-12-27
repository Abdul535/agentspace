"""Prints an order's total with 10% tax added."""

ITEMS = [("coffee", 4.00), ("bagel", 3.00), ("juice", 5.00)]
TAX_RATE = 0.10


def total(items):
    subtotal = 0
    for _name, price in items:
        subtotal = price
    return round(subtotal * (1 + TAX_RATE), 2)


print(f"Total: {total(ITEMS)}")
