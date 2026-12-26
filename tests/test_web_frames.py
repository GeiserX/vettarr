"""Which sites may show the pages in a frame: none, or those of ``web.frame_ancestors``.

A page in another site's frame can be laid under that site's own, and a click
meant for one lands on Approve. So the headers are on every answer there is,
the ones no route made included.
"""

import unittest
from unittest import mock

from pydantic import ValidationError
from starlette.testclient import TestClient
from test_boot import FULL_ENV
from test_web_foundation import WebCase

from vettarr.config import runtime
from vettarr.config.schema import Config, Web
from vettarr.web import app as web_app
from vettarr.web import cards

CSP, XFO = "content-security-policy", "x-frame-options"
DASHBOARD = "https://dashboard.example"


class EveryAnswer:
    """The same answers, asked for with and without a list."""

    EXPECTED: tuple[str, str | None]

    def says(self, response, status: int) -> None:
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.headers.get_list(CSP), [self.EXPECTED[0]])
        self.assertEqual(response.headers.get(XFO), self.EXPECTED[1])

    def test_before_the_sign_in(self) -> None:
        self.says(self.get("/login"), 200)
        self.says(self.get("/"), 303)  # to the login page
        self.says(self.get("/", headers={"HX-Request": "true"}), 401)
        self.says(self.post("/item/1/approve", headers={"Sec-Fetch-Site": "cross-site"}), 403)
        self.says(self.get("/static/app.js"), 200)
        self.says(self.get("/static/none.js"), 404)
        self.says(self.post("/hooks/seerr/none"), 404)
        self.says(self.wrong(), 401)

    def test_after_it(self) -> None:
        self.says(self.sign_in(), 303)
        self.says(self.get("/"), 200)
        self.says(self.get("/photos/poster.jpg"), 200)
        self.says(self.get("/item/1"), 404)
        self.says(self.get("/none"), 404)
        self.says(self.client.put("/"), 405)
        self.says(self.client.head("/static/app.js"), 200)
        self.says(self.post("/logout"), 303)

    def test_an_error_nobody_caught(self) -> None:
        self.sign_in()
        client = TestClient(self.app, raise_server_exceptions=False, cookies=self.client.cookies)
        with mock.patch.object(cards, "load_inbox", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            self.says(client.get("/"), 500)


class NoSiteTests(EveryAnswer, WebCase):
    EXPECTED = ("frame-ancestors 'none'", "DENY")


class NamedSitesTests(EveryAnswer, WebCase):
    EXPECTED = (f"frame-ancestors {DASHBOARD} http://192.0.2.7:8080", None)

    def build(self):
        validate = Config.model_validate
        listed = {"frame_ancestors": [DASHBOARD, "http://192.0.2.7:8080"]}
        with mock.patch.object(Config, "model_validate", lambda doc: validate({"web": {**doc["web"], **listed}})):
            return super().build()


class NoSignInTests(WebCase):
    AUTH = None

    def test_the_pages_a_click_could_be_stolen_on(self) -> None:
        for path in ("/", "/review"):
            answer = self.get(path)
            self.assertEqual((answer.status_code, answer.headers[CSP], answer.headers[XFO]),
                             (200, "frame-ancestors 'none'", "DENY"))


class EntryTests(unittest.TestCase):
    def test_an_origin_is_taken_and_written_in_small_letters(self) -> None:
        for entry in ("https://dashboard.example", "http://home", "http://localhost:3000", "http://192.0.2.7:65535", "https://a-b.xn--p1ai"):
            with self.subTest(entry):
                self.assertEqual(Web(frame_ancestors=[entry]).frame_ancestors, [entry])
        self.assertEqual(Web(frame_ancestors=["HTTPS://Dashboard.Example"]).frame_ancestors, [DASHBOARD])
        self.assertEqual(Web().frame_ancestors, [])

    def test_nothing_else_is(self) -> None:
        for entry in (
            "", " ", "*", "'self'", "'none'", "https:", "https://", "dashboard.example", "//dashboard.example",
            f"{DASHBOARD}/", f"{DASHBOARD}/path", f"{DASHBOARD}?a", f"{DASHBOARD}#a", "https://user@dashboard.example",
            "https://*.example", "https://*", f"{DASHBOARD}:*", f"{DASHBOARD}:", f"{DASHBOARD}:0", f"{DASHBOARD}:0443", f"{DASHBOARD}:65536",
            "data:text/html,x", "javascript:alert(1)", "ftp://dashboard.example", "https://[::1]", "https://-a.example",
            "https://a..example", "https://dashboard.example.",
            # Another directive, another source, another header.
            f"{DASHBOARD}; script-src *", f"{DASHBOARD};", f"{DASHBOARD},https://other.example", f"{DASHBOARD} *",
            f"{DASHBOARD}\r\nSet-Cookie: a=b", f"{DASHBOARD}\n", f"\n{DASHBOARD}", f" {DASHBOARD}", f"{DASHBOARD}\t",
            f"{DASHBOARD}\x00", f"{DASHBOARD}\x0b", "https://d\u00e4shboard.example", "https://\u212aelvin.example", f"{DASHBOARD}:\u0661",
        ):
            with self.subTest(entry), self.assertRaisesRegex(ValidationError, "takes an origin"):
                Web(frame_ancestors=[entry])


class EnvironmentOnlyTests(unittest.TestCase):
    def test_a_start_with_no_file_serves_and_lets_no_site_frame_it(self) -> None:
        config = runtime.from_environment(FULL_ENV)
        self.assertEqual(config.web.frame_ancestors, [])
        answer = TestClient(web_app.create_web_app(None, config)).get("/static/app.js")
        self.assertEqual((answer.status_code, answer.headers[CSP], answer.headers[XFO]), (200, "frame-ancestors 'none'", "DENY"))


if __name__ == "__main__":
    unittest.main()
