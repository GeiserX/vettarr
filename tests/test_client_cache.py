"""The client of a service whose address was changed: let go of, closed, and never under a running request."""

import asyncio
import gc
import unittest
from unittest import mock

import httpx
from test_delivery import API_KEY, config

from vettarr import client_cache, delivery
from vettarr.checker import jellyfin_client
from vettarr.config.schema import Config
from vettarr.delivery.http import DeliveryError
from vettarr.web import connections


class Wire(httpx.AsyncBaseTransport):
    """One client's connections. ``gate`` holds its answers back; ``closed`` says they are gone."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.gate = asyncio.Event()
        self.gate.set()
        self.asked = asyncio.Event()
        self.closed = False
        self.requests = 0

    async def handle_async_request(self, request):
        assert not self.closed, "a request on a closed client"
        self.requests += 1
        self.asked.set()
        await self.gate.wait()
        assert not self.closed, "closed under a running request"
        return httpx.Response(self.status, json={"version": "1", "Items": [{"ProviderIds": {"Tmdb": "7"}}]})

    async def aclose(self) -> None:
        self.closed = True


def moved(name: str, port: int, **changes) -> Config:
    """The delivery tests' config with one service at another port."""
    doc = config({}).model_dump(mode="python", by_alias=True, exclude_unset=True)
    block = {"url": f"http://{name}.example:{port}", "api_key": API_KEY, **changes}
    if name == "seerr":
        block["user_id"] = 2
    doc.setdefault("integrations", {})[name] = block
    return Config.model_validate(doc)


class CacheCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.wires: list[Wire] = []
        self.status = 200
        patchers = [mock.patch.dict(delivery._clients, clear=True), mock.patch.dict(jellyfin_client._clients, clear=True)]
        for module, name in (
            (delivery, "RadarrClient"), (delivery, "SonarrClient"), (delivery, "SeerrClient"),
            (delivery, "AbreqClient"), (jellyfin_client, "JellyfinClient"),
        ):
            patchers.append(mock.patch.object(module, name, self.wired(getattr(module, name))))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def wired(self, real):
        def build(*args):
            self.wires.append(Wire(self.status))
            return real(*args, http=httpx.AsyncClient(transport=self.wires[-1]))

        return build

    @staticmethod
    async def settle() -> None:
        """Let what the loop was handed run."""
        for _ in range(5):
            await asyncio.sleep(0)

    def client(self, name: str, cfg: Config):
        return jellyfin_client.client_for(cfg) if name == "jellyfin" else delivery.client_for(name, cfg)


class ReplacedTests(CacheCase):
    SERVICES = ("radarr", "sonarr", "seerr", "abreq", "jellyfin")

    async def test_a_new_address_or_key_closes_the_old_client_and_keeps_one(self) -> None:
        for name in self.SERVICES:
            for changes in ({"port": 2}, {"port": 1, "api_key": "z" * 32}):
                with self.subTest(name, changes=changes):
                    self.wires.clear()
                    self.client(name, moved(name, 1))
                    self.client(name, moved(name, 1))
                    self.assertEqual(len(self.wires), 1)
                    self.client(name, moved(name, **changes))
                    await self.settle()
                    self.assertEqual([w.closed for w in self.wires], [True, False])
                    self.client(name, moved(name, 9))  # so the next round starts on its own
        self.assertEqual(sorted(delivery._clients), ["abreq", "radarr", "seerr", "sonarr"])
        self.assertEqual(list(jellyfin_client._clients), ["jellyfin"])

    async def test_one_that_is_switched_off_is_closed_too(self) -> None:
        for name in self.SERVICES:
            with self.subTest(name):
                self.wires.clear()
                self.client(name, moved(name, 1))
                self.assertIsNone(self.client(name, moved(name, 1, enabled=False)))
                await self.settle()
                self.assertEqual([w.closed for w in self.wires], [True])

    async def test_a_running_request_gets_its_answer_and_then_the_client_closes(self) -> None:
        asks = {
            "radarr": lambda c: c.test(), "jellyfin": lambda c: c.has_tmdb_id(7, "movie", ["Title"]),
        }
        for name, ask in asks.items():
            with self.subTest(name):
                self.wires.clear()
                running = asyncio.create_task(ask(self.client(name, moved(name, 1))))
                old = self.wires[0]
                old.gate.clear()
                await old.asked.wait()
                self.client(name, moved(name, 2))
                gc.collect()
                await self.settle()
                self.assertFalse(old.closed)
                old.gate.set()
                self.assertTrue(await running)
                del running
                await self.settle()
                self.assertTrue(old.closed)

    async def test_a_hand_over_ends_on_the_client_it_began_with(self) -> None:
        """It asks several things in a row: between two of them no request runs, and the client is still in use."""
        client = self.client("radarr", moved("radarr", 1))
        await client.test()
        self.client("radarr", moved("radarr", 2))
        await self.settle()
        await client.test()
        self.assertEqual((self.wires[0].requests, self.wires[0].closed), (2, False))
        del client
        await self.settle()
        self.assertTrue(self.wires[0].closed)

    async def test_a_close_that_fails_is_nobody_s_error(self) -> None:
        self.client("radarr", moved("radarr", 1))
        with mock.patch.object(Wire, "aclose", side_effect=OSError("gone")):
            self.client("radarr", moved("radarr", 2))
            await self.settle()
        self.assertEqual(client_cache._closing, set())


class ConnectionTestTests(CacheCase):
    async def test_the_setup_page_s_test_leaves_the_app_s_client_alone_and_closes_its_own(self) -> None:
        for name in connections.DELIVERY_TARGETS:
            with self.subTest(name):
                self.wires.clear()
                app = self.client(name, moved(name, 1))
                await connections.test(name, moved(name, 2))
                self.assertEqual([w.closed for w in self.wires], [False, True])
                self.assertIs(self.client(name, moved(name, 1)), app)

    async def test_a_test_that_fails_closes_its_client_too(self) -> None:
        self.status = 401
        with self.assertRaises(DeliveryError):
            await delivery.test_connection("radarr", moved("radarr", 1))
        self.assertEqual([w.closed for w in self.wires], [True])
        with self.assertRaisesRegex(DeliveryError, "not enabled"):
            await delivery.test_connection("radarr", moved("radarr", 1, enabled=False))


if __name__ == "__main__":
    unittest.main()
