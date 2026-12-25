"""The service answers its own page on this Mac, and refuses a request another website sends or one sent under another
name than this Mac's, which a website can point at it."""

import unittest

from fastapi.testclient import TestClient

from backend.tests import isolation  # Imported first: keeps the tests off DayWright's own data.
from backend.app.main import create_app

# The address the service on DayWright's own data answers at.
OWN_ADDRESS = "http://127.0.0.1:8421"


class LocalRequestTests(unittest.TestCase):
    """The service as `npm run api` starts it, on the isolated tests' database."""

    @classmethod
    def setUpClass(cls):
        """One service for every test; none changes it."""
        cls.app = create_app()

    def ask(self, address=OWN_ADDRESS, method="GET", path="/api/health", **headers):
        """The status the service answers a request to `address` with, underscores in header names read as dashes."""
        sent = {name.replace("_", "-"): value for name, value in headers.items()}
        return TestClient(self.app, base_url=address).request(method, path, headers=sent).status_code

    def test_its_own_page_and_the_development_interface_are_answered(self):
        for address in (OWN_ADDRESS, "http://localhost:8421", "http://127.0.0.1:5173"):
            with self.subTest(address):
                self.assertEqual(self.ask(address), 200)
                self.assertEqual(self.ask(address, origin=address, sec_fetch_site="same-origin"), 200)
                self.assertEqual(self.ask(address, sec_fetch_site="none"), 200)

    def test_another_name_for_this_mac_is_refused(self):
        for address in ("http://evil.example:8421", "http://127.0.0.1.evil.example:8421", "http://localhost.evil.example"):
            with self.subTest(address):
                self.assertEqual(self.ask(address), 403)
                self.assertEqual(self.ask(address, "POST", "/api/day/pause", origin=address), 403)

    def test_another_websites_page_is_refused(self):
        for headers in ({"origin": "https://evil.example"}, {"origin": "null"}, {"origin": "http://127.0.0.1:3000"},
                        {"sec_fetch_site": "cross-site"}, {"sec_fetch_site": "same-site"}):
            with self.subTest(headers):
                self.assertEqual(self.ask(method="POST", path="/api/day/pause", **headers), 403)

    def test_the_page_itself_opens_from_the_desktop_apps_start_screen(self):
        self.assertNotEqual(self.ask(path="/", sec_fetch_site="cross-site"), 403)


if __name__ == "__main__":
    unittest.main()
