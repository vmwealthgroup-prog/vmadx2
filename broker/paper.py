
"""Paper broker: deterministic simulated fills with explicit quantities."""

import itertools
import threading

_ids = itertools.count(1)


class PaperBroker:
    def __init__(self):
        self._orders = {}
        self._lock = threading.RLock()

    def place(self, trading_symbol: str, qty: int, side: str, price=None, **_):
        qty = int(qty)
        side = str(side).upper()

        if qty <= 0:
            raise ValueError("Paper order quantity must be positive")

        if side not in ("B", "S"):
            raise ValueError("Paper order side must be B or S")

        order_no = f"PAPER-{next(_ids)}"

        order = {
            "order_no": order_no,
            "symbol": trading_symbol,
            "quantity": qty,
            "side": side,
            "status": "complete",
            "filled_quantity": qty,
            "unfilled_quantity": 0,
            "avg_price": float(price) if price is not None else None,
            "reason": "",
        }

        with self._lock:
            self._orders[order_no] = order

        return {
            "order_no": order_no,
            "raw": {"paper": True},
        }

    def cancel(self, order_no: str):
        with self._lock:
            order = self._orders.get(str(order_no))

            if order is None:
                raise ValueError(f"Unknown paper order: {order_no}")

            if order["status"] not in ("complete", "completed", "traded"):
                order["status"] = "cancelled"

            return {"paper": True, "order_no": str(order_no)}

    def order_status(self, order_no: str, **_):
        with self._lock:
            order = self._orders.get(str(order_no))

            if order is None:
                return {
                    "status": "unknown",
                    "avg_price": None,
                    "reason": "Paper order not found",
                    "quantity": None,
                    "filled_quantity": None,
                    "unfilled_quantity": None,
                }

            return {
                "status": order["status"],
                "avg_price": order["avg_price"],
                "reason": order["reason"],
                "quantity": order["quantity"],
                "filled_quantity": order["filled_quantity"],
                "unfilled_quantity": order["unfilled_quantity"],
            }
