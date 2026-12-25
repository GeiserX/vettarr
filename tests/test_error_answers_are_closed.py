"""An HTTP error is an open answer: left to the garbage collector, its connection stays open."""

from __future__ import annotations

import io
import unittest
import urllib.error
from unittest import mock

from vettarr.checker import book_client, imdb_client


class ErrorAnswerTests(unittest.TestCase):
    def test_a_client_closes_the_answer_that_refused_it(self) -> None:
        for module, ask in (
            (book_client, lambda: book_client._get_json("https://catalogue.invalid/search")),
            (imdb_client, lambda: imdb_client._post_graphql("tt0000001")),
        ):
            with self.subTest(module=module.__name__):
                body = io.BytesIO(b"no")
                refused = urllib.error.HTTPError("https://catalogue.invalid", 403, "Forbidden", {}, body)
                with mock.patch.object(module, "_pace"), \
                        mock.patch.object(module.urllib.request, "urlopen", side_effect=refused):
                    self.assertEqual(ask(), (None, "http 403"))
                self.assertTrue(body.closed)


if __name__ == "__main__":
    unittest.main()
