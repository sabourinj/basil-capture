"""Putting a product on the shopping list from a result screen.

An empty shelf is the usual reason to add something, so a product with
nothing in stock must go on the list like any other (sabourinj/Basil#61).

Run from pi/:  python3 -m unittest discover -s tests
"""
import os
import sys
import threading
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import requests  # noqa: F401
except ImportError:
    stub = types.ModuleType("requests")
    stub.RequestException = type("RequestException", (Exception,), {})
    stub.Timeout = type("Timeout", (stub.RequestException,), {})
    stub.Session = object
    sys.modules["requests"] = stub

from basil_capture.grocy_client import GrocyClient, GrocyError  # noqa: E402
from test_display import DisplayTestCase  # noqa: E402


class Reply:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class Server:
    """Answers every POST with a canned reply and keeps the call. A GET is the
    by-barcode lookup, answered with [product] (None: an unknown barcode)."""

    def __init__(self, reply, product=None, stock="0"):
        self.reply = reply
        self.product = product
        self.stock = stock
        self.posts = []

    def post(self, url, json=None, **kw):
        self.posts.append((url, json))
        return self.reply

    def get(self, url, **kw):
        if self.product is None:
            return Reply(400, {"error_message": "No product with barcode"})
        return Reply(200, {"product": self.product,
                           "stock_amount": self.stock})


MILK = {"id": 1535, "name": "Milk"}
# basil-server's words (services/stock.py); grocy's are the same
CONSUME_EMPTY = ("Amount to be consumed cannot be > current unopened stock "
                 "amount (if supplied, at the desired location)")
OPEN_EMPTY = ("Amount to be opened cannot be > current unopened stock amount "
              "(if supplied, at the desired location)")


def client_for(server):
    client = GrocyClient.__new__(GrocyClient)
    client.base_url = "http://basil.test/api"
    client.session = server
    client.timeout = 1
    client._lock = threading.Lock()
    return client


class EmptyShelfOnScreenTest(DisplayTestCase):
    def setUp(self):
        super().setUp()
        self.listed = []
        self.d.set_list_handler(self.listed.append)

    def test_a_lookup_with_none_in_stock_goes_on_the_list(self):
        self.d.show_found("Milk", 0, product_id="p9")
        self.assertEqual(self.status()["badge"], "None in stock")
        self.assertEqual(self.status()["list_id"], "p9")
        self.d._handle_list("p9")
        self.assertEqual(self.listed, ["p9"])
        msg = self.status()
        self.assertEqual(msg["status"], "success")
        self.assertEqual(msg["title"], "Added to list")
        self.assertEqual(msg["body"], "Milk")
        self.assertEqual(msg["badge"], "", "the stock pill goes with the result")

    def test_consuming_the_last_one_can_still_go_on_the_list(self):
        self.d.show_success("Milk", 1, 0, undo_id="t1", product_id="p9",
                            barcode="123")
        self.assertEqual(self.status()["badge"], "Last available")
        self.d._handle_list("p9")
        self.assertEqual(self.listed, ["p9"])
        self.assertEqual(self.status()["title"], "Added to list")

    def test_a_refused_add_shows_what_the_server_said(self):
        def refuse(pid):
            raise GrocyError("Shopping list does not exist",
                             "Shopping list does not exist")
        self.d.set_list_handler(refuse)
        self.d.show_found("Milk", 0, product_id="p9")
        self.d._handle_list("p9")
        msg = self.status()
        self.assertEqual(msg["title"], "Not added")
        self.assertEqual(msg["body"], "Shopping list does not exist")
        self.assertEqual(msg["badge"], "")


class AddToListClientTest(unittest.TestCase):
    def test_posts_the_product_whatever_its_stock(self):
        server = Server(Reply(204))
        client_for(server).add_to_shopping_list("1535", list_id=1, amount=1)
        url, body = server.posts[0]
        self.assertTrue(url.endswith("/stock/shoppinglist/add-product"))
        self.assertEqual(body, {"product_id": 1535, "list_id": 1,
                                "product_amount": 1})

    def test_a_refusal_is_the_servers_words_never_a_stock_message(self):
        server = Server(Reply(400, {"error_message": "Shopping list does not exist"}))
        with self.assertRaises(GrocyError) as caught:
            client_for(server).add_to_shopping_list("1535")
        self.assertEqual(caught.exception.user_message,
                         "Shopping list does not exist")
        self.assertFalse(caught.exception.server_side)



class EmptyShelfRefusalTest(unittest.TestCase):
    """A consume or open of a product with none in stock says which product,
    so the screen can offer the shopping list."""

    def test_consume_of_an_empty_shelf_names_the_product(self):
        server = Server(Reply(400, {"error_message": CONSUME_EMPTY}), MILK)
        with self.assertRaises(GrocyError) as caught:
            client_for(server).consume_by_barcode("4006381333931")
        self.assertEqual(caught.exception.user_message, "Out of stock")
        self.assertEqual(caught.exception.empty_shelf, ("Milk", 0, "1535"))

    def test_open_of_an_empty_shelf_names_the_product(self):
        server = Server(Reply(400, {"error_message": OPEN_EMPTY}), MILK)
        with self.assertRaises(GrocyError) as caught:
            client_for(server).open_by_barcode("4006381333931")
        self.assertEqual(caught.exception.empty_shelf, ("Milk", 0, "1535"))

    def test_other_refusals_offer_nothing(self):
        server = Server(Reply(400, {"error_message": "Product can't be opened"}),
                        MILK, stock="3")
        with self.assertRaises(GrocyError) as caught:
            client_for(server).open_by_barcode("4006381333931")
        self.assertIsNone(caught.exception.empty_shelf)


class EmptyShelfScreenTest(DisplayTestCase):
    def setUp(self):
        super().setUp()
        self.listed = []
        self.d.set_list_handler(self.listed.append)

    def test_an_empty_shelf_offers_the_list_and_nothing_else(self):
        self.d.show_scanning("123")
        self.d.show_empty_shelf(("Milk", 0, "1535"))
        msg = self.status()
        self.assertEqual(msg["status"], "found", "nothing was booked")
        self.assertEqual(msg["title"], "Out of stock")
        self.assertEqual(msg["body"], "Milk")
        self.assertEqual(msg["badge"], "None in stock")
        self.assertEqual(msg["list_id"], "1535")
        self.assertEqual(msg["undo_id"], "")
        self.assertEqual(msg["repeat_id"], "")
        self.assertEqual(msg["print_id"], "")

    def test_and_the_cart_puts_it_on_the_list(self):
        self.d.show_empty_shelf(("Milk", 0, "1535"))
        self.d._handle_list("1535")
        self.assertEqual(self.listed, ["1535"])
        self.assertEqual(self.status()["title"], "Added to list")

    def test_plus_one_after_the_last_one_lands_on_the_cart(self):
        # What happened on January 1 (sabourinj/Basil#61): the last Spicy
        # Kung Pao Bowl was consumed ("Last available"), the next tap went
        # to +1, the extra consume was refused, and the screen said
        # "Not added / Out of stock" - which read as the list refusing it.
        def refused(*a):
            raise GrocyError(CONSUME_EMPTY, "Out of stock",
                             empty_shelf=("Spicy Kung Pao Bowl", 0, "1310"))
        self.d.set_repeat_handler(refused)
        self.d.show_success("Spicy Kung Pao Bowl", 1, 0, undo_id="t1",
                            product_id="1310", barcode="123")
        self.assertEqual(self.status()["badge"], "Last available")
        self.d._handle_repeat(self.status()["repeat_id"])
        msg = self.status()
        self.assertNotEqual(msg["title"], "Not added")
        self.assertEqual(msg["title"], "Out of stock")
        self.assertEqual(msg["list_id"], "1310")
        self.assertEqual(msg["repeat_id"], "", "no second +1 into an empty shelf")
        self.assertTrue(self.d._hold_until > 0, "idle waits for the screen")
        self.d._handle_list("1310")
        self.assertEqual(self.listed, ["1310"])
        self.assertEqual(self.status()["title"], "Added to list")

    def test_an_open_with_everything_already_open_says_so(self):
        self.d.show_empty_shelf(("Milk", 2, "1535"), action="open")
        self.assertEqual(self.status()["title"], "Nothing to open")
        self.assertEqual(self.status()["badge"], "2 in stock")


if __name__ == "__main__":
    unittest.main()
