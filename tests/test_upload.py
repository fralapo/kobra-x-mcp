"""File upload: digest in a single pass, reply in pieces, redirects, truncated listing.

Only the spy and a fake HTTP server on 127.0.0.1.
"""

from __future__ import annotations

import loopback_guard  # noqa: F401, I001  (refuses to run unless KOBRA_HOST is loopback)

import asyncio
import hashlib
import io
import json
import os
import tempfile
import unittest
from typing import Any

from spy import SECRET_TOKEN, Scenario, install, server  # noqa: I001
from test_server import MODES, _fast, call

from aiohttp import web

CONTENT = b"G28\n" * 50_000  # 200 kB: several read blocks


class HashingReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "a.gcode")
        with open(self.path, "wb") as handle:
            handle.write(CONTENT)
        self.sha = hashlib.sha256(CONTENT).hexdigest()

    def _reader(self, size: int = len(CONTENT), sha: str | None = None) -> server._HashingReader:  # noqa: SLF001
        reader = server._HashingReader(io.FileIO(self.path, "rb"), size, sha or self.sha)  # noqa: SLF001
        self.addCleanup(reader.close)
        return reader

    def _drain(self, reader: Any, step: int) -> tuple[bytes, bool]:
        out = b""
        try:
            while chunk := reader.read(step):
                self.assertLessEqual(len(chunk), step)
                out += chunk
        except server._ContentChanged:  # noqa: SLF001
            return out, True
        return out, False

    def test_same_content_is_delivered_and_verified(self) -> None:
        for step in (1000, 64 * 1024, 1024 * 1024):
            reader = self._reader()
            self.assertFalse(reader.verified)
            out, raised = self._drain(reader, step)
            self.assertFalse(raised)
            self.assertEqual(out, CONTENT)
            self.assertTrue(reader.verified)
            self.assertFalse(reader.changed)
            self.assertEqual(reader.tell(), len(CONTENT))

    def test_changed_content_stops_before_the_end(self) -> None:
        with open(self.path, "r+b") as handle:  # same size, last block different
            handle.seek(len(CONTENT) - 4)
            handle.write(b"G29\n")
        for step in (1000, 64 * 1024, 1024 * 1024):
            reader = self._reader()
            out, raised = self._drain(reader, step)
            self.assertTrue(raised, step)
            self.assertLess(len(out), len(CONTENT), "the whole file was handed out despite the different digest")
            self.assertTrue(reader.changed)
            self.assertFalse(reader.verified)

    def test_shorter_and_longer_files_are_changes(self) -> None:
        for size in (len(CONTENT) - 10, len(CONTENT) + 10):
            reader = self._reader(size=size)
            out, raised = self._drain(reader, 64 * 1024)
            self.assertTrue(raised, size)
            self.assertLess(len(out), min(size, len(CONTENT)))
            self.assertFalse(reader.verified)

    def test_rewind_starts_again(self) -> None:
        reader = self._reader()
        reader.read(1000)
        self.assertEqual(reader.seek(0), 0)
        out, raised = self._drain(reader, 64 * 1024)
        self.assertFalse(raised)
        self.assertEqual(out, CONTENT)
        self.assertTrue(reader.verified)

    def test_timeout_scales_with_size(self) -> None:
        self.assertEqual(server.upload_timeout(1), server.UPLOAD_TIMEOUT)
        self.assertEqual(server.upload_timeout(50 * 1024 * 1024), server.UPLOAD_TIMEOUT)
        biggest = server.upload_timeout(server.MAX_UPLOAD_BYTES)
        self.assertGreater(biggest, 3 * server.UPLOAD_TIMEOUT)
        self.assertGreater(biggest, server.upload_timeout(server.MAX_UPLOAD_BYTES // 2))


class UploadServerCase(unittest.IsolatedAsyncioTestCase):
    """Fake printer with its own ``/gcode_upload`` on 127.0.0.1."""

    reply_mode = "ok"

    async def asyncSetUp(self) -> None:
        _fast()
        self.received: list[dict[str, Any]] = []
        self.elsewhere: list[str] = []
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/gcode_upload", self._handler)
        app.router.add_route("*", "/elsewhere", self._elsewhere)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        self.scenario = Scenario(upload_url=f"http://127.0.0.1:{self.port}/gcode_upload?s={SECRET_TOKEN}")
        self.printer = install(self.scenario, host="127.0.0.1", http_port=self.port)
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "part.gcode")
        with open(self.path, "wb") as handle:
            handle.write(CONTENT)
        self.sha = hashlib.sha256(CONTENT).hexdigest()
        server._SHA_CACHE.clear()  # noqa: SLF001

    async def asyncTearDown(self) -> None:
        await self.runner.cleanup()
        self.tmp.cleanup()

    async def _elsewhere(self, request: web.Request) -> web.Response:
        self.elsewhere.append(request.method)
        await request.read()
        return web.json_response({"code": 200, "data": {"gcode": "x"}})

    async def _handler(self, request: web.Request) -> web.StreamResponse:
        if self.reply_mode == "redirect":
            await request.read()
            self.received.append({"redirect": True})
            return web.Response(status=307, headers={"Location": f"http://127.0.0.1:{self.port}/elsewhere"})
        form = await request.post()  # a body shorter than the Content-Length fails here
        content = form["gcode"].file.read()
        self.received.append({
            "filename": form["filename"], "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest(),
            "content_length": request.headers.get("Content-Length"), "chunked": request.headers.get("Transfer-Encoding"),
        })
        self.scenario.files.append({"filename": form["filename"], "is_dir": False, "size": len(content)})
        answer = json.dumps({"code": 200, "data": {"gcode": form["filename"]}, "message": "success"}).encode()
        if self.reply_mode == "long":
            answer = json.dumps({"code": 200, "data": {"gcode": form["filename"]}, "message": "x" * 100_000}).encode()
        if self.reply_mode in ("split", "long"):
            response = web.StreamResponse(status=200, headers={"Content-Type": "application/json"})
            await response.prepare(request)
            half = len(answer) // 2
            await response.write(answer[:half])
            await asyncio.sleep(0.15)  # the rest arrives in a second packet
            await response.write(answer[half:])
            await response.write_eof()
            return response
        return web.Response(body=answer, content_type="application/json")

    def _rewrite_same_size_same_mtime(self) -> None:
        """Change the content keeping the same size and modification time."""
        before = os.stat(self.path)
        with open(self.path, "r+b") as handle:
            handle.seek(len(CONTENT) - 4)
            handle.write(b"G29\n")
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = os.stat(self.path)
        assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


class UploadHashTests(UploadServerCase):
    """Review 7: the digest shown to the person is the one of the bytes sent."""

    async def test_one_hash_pass_and_one_send_pass(self) -> None:
        hashed: list[str] = []
        readers: list[Any] = []
        original_sha, original_reader = server._sha256, server._HashingReader  # noqa: SLF001

        def counting_sha(path: str) -> str:
            hashed.append(path)
            return original_sha(path)

        class CountingReader(original_reader):  # type: ignore[misc, valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                readers.append(self)

        server._sha256, server._HashingReader = counting_sha, CountingReader  # noqa: SLF001
        try:
            for index, mode in enumerate(MODES):
                hashed.clear()
                readers.clear()
                server._SHA_CACHE.clear()  # noqa: SLF001
                name = f"part{index}.gcode"
                _r, data, asked = await call("upload_file", {"local_path": self.path, "remote_name": name, "confirm": True}, mode=mode)
                self.assertEqual(data["outcome"], "accepted", (mode, data))
                # One read for the digest shown and one for the send: no third checking pass.
                self.assertEqual(len(hashed), 1, (mode, hashed))
                self.assertEqual(len(readers), 1, mode)
                self.assertTrue(readers[0].verified)
                self.assertIs(data["sent_sha256_matches_confirmed"], True)
                self.assertIn(self.sha[:12], asked[0])
                got = self.received[-1]
                self.assertEqual(got["sha256"], self.sha)
                self.assertEqual(got["bytes"], len(CONTENT))
                self.assertIsNone(got["chunked"])
                self.assertGreater(int(got["content_length"]), len(CONTENT))
        finally:
            server._sha256, server._HashingReader = original_sha, original_reader  # noqa: SLF001

    async def test_content_changed_between_hash_and_send(self) -> None:
        """Same size and same date: it is found out only from the digest computed while sending."""
        for mode in MODES:
            with open(self.path, "wb") as handle:
                handle.write(CONTENT)
            server._SHA_CACHE.clear()  # noqa: SLF001
            _r, data, asked = await call(
                "upload_file", {"local_path": self.path, "confirm": True},
                hook=self._rewrite_same_size_same_mtime, mode=mode,
            )
            self.assertGreaterEqual(len(asked), 1)
            self.assertEqual(data.get("outcome"), "uncertain", (mode, data))
            self.assertIn("sha256", data["detail"])
            self.assertNotIn(SECRET_TOKEN, json.dumps(data))
        # The body stopped before the end: the fake printer did not receive any complete file.
        self.assertEqual(self.received, [])
        self.assertFalse([f for f in self.scenario.files if f["filename"] == "part.gcode"])

    async def test_file_edited_during_confirmation_is_not_sent(self) -> None:
        edited: list[bool] = []

        def edit() -> None:
            if not edited:  # a single change, while the person reads the first question
                edited.append(True)
                with open(self.path, "ab") as handle:
                    handle.write(b"M84\n")

        for mode in MODES:
            edited.clear()
            with open(self.path, "wb") as handle:
                handle.write(CONTENT)
            _r, data, asked = await call("upload_file", {"local_path": self.path, "confirm": True}, hook=edit, mode=mode)
            if "outcome" in data:
                # New protocol: the question is asked again about the new file, and that is what gets sent.
                self.assertEqual(mode, "auto", data)
                self.assertEqual(len(asked), 2)
                self.assertNotEqual(asked[0], asked[1])
                self.assertEqual(data["outcome"], "accepted", data)
                self.assertEqual(self.received[-1]["bytes"], os.path.getsize(self.path))
                self.assertEqual(self.received[-1]["sha256"], hashlib.sha256(CONTENT + b"M84\n").hexdigest())
                self.scenario.files = [f for f in self.scenario.files if f["filename"] != "part.gcode"]
                self.received.clear()
            else:
                self.assertIs(data.get("executed"), False, (mode, data))
                self.assertEqual(self.received, [])

    async def test_stale_plan_is_not_sent(self) -> None:
        plan = await server._build_upload(self.path, None)  # noqa: SLF001
        with open(self.path, "ab") as handle:
            handle.write(b"M84\n")
        out = await self.printer._perform_upload(plan)  # noqa: SLF001
        self.assertEqual(out["outcome"], "not_sent", out)
        self.assertEqual(self.received, [])

        os.remove(self.path)
        out = await self.printer._perform_upload(plan)  # noqa: SLF001
        self.assertEqual(out["outcome"], "not_sent", out)

    async def test_stale_mtime_alone_is_not_sent(self) -> None:
        """Same size, different modification time: the plan's ``mtime_ns`` key must be checked."""
        plan = await server._build_upload(self.path, None)  # noqa: SLF001
        before = os.stat(self.path)
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        self.assertEqual(os.stat(self.path).st_size, plan.data["size"])
        out = await self.printer._perform_upload(plan)  # noqa: SLF001
        self.assertEqual(out["outcome"], "not_sent", out)
        self.assertIn("changed after the confirmation", out["detail"])
        self.assertEqual(self.received, [])


class UploadReplyTests(UploadServerCase):
    async def test_reply_in_two_packets_is_read_whole(self) -> None:
        self.reply_mode = "split"
        _r, data, _ = await call("upload_file", {"local_path": self.path, "confirm": True})
        self.assertEqual(data["outcome"], "accepted", data)
        self.assertEqual(data["stored_name"], "part.gcode")
        self.assertTrue(data["verified_in_listing"])

    async def test_oversized_reply_is_uncertain(self) -> None:
        self.reply_mode = "long"
        _r, data, _ = await call("upload_file", {"local_path": self.path, "confirm": True})
        self.assertEqual(data["outcome"], "uncertain", data)
        self.assertNotIn(SECRET_TOKEN, json.dumps(data))

    async def test_redirect_is_not_followed(self) -> None:
        self.reply_mode = "redirect"
        _r, data, _ = await call("upload_file", {"local_path": self.path, "confirm": True})
        self.assertEqual(data["outcome"], "rejected", data)
        self.assertIn("307", data["detail"])
        self.assertEqual(self.received, [{"redirect": True}])
        self.assertEqual(self.elsewhere, [], "the file (and the token) were sent to another address")
        self.assertNotIn(SECRET_TOKEN, json.dumps(data))


class TruncatedListingTests(unittest.IsolatedAsyncioTestCase):
    """Review 7: a truncated listing does not count as proof that a name is free."""

    def setUp(self) -> None:
        _fast()
        self.saved_pages = server.FILE_MAX_PAGES
        server.FILE_MAX_PAGES = 3  # at most 150 entries read
        self.addCleanup(setattr, server, "FILE_MAX_PAGES", self.saved_pages)
        self.scenario = Scenario()
        self.printer = install(self.scenario)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "f0170.gcode")
        with open(self.path, "wb") as handle:
            handle.write(b"G28\n")

    def _files(self, count: int) -> None:
        self.scenario.files = [{"filename": f"f{i:04d}.gcode", "is_dir": False, "size": 10 + i} for i in range(count)]

    async def test_paging_reads_everything_under_the_limit(self) -> None:
        self._files(120)
        listing = await self.printer.list_files("/")
        self.assertEqual(len(listing), 120)
        self.assertTrue(listing.complete)
        _r, data, _ = await call("list_files", {})
        self.assertEqual(data["count"], 120)
        self.assertIs(data["listing_complete"], True)

    async def test_exact_page_boundary_is_complete(self) -> None:
        self._files(100)
        listing = await self.printer.list_files("/")
        self.assertEqual(len(listing), 100)
        self.assertTrue(listing.complete)

    async def test_over_the_limit_is_declared(self) -> None:
        self._files(200)
        listing = await self.printer.list_files("/")
        self.assertEqual(len(listing), 150)
        self.assertFalse(listing.complete)
        _r, data, _ = await call("list_files", {})
        self.assertIs(data["listing_complete"], False)
        self.assertIn("incomplete", data["note"])

    async def test_gcode_3mf_refused_when_unpacked_name_exists(self) -> None:
        # Acceptance test 2026-12-01: the Kobra X stores X.gcode.3mf as X.gcode, over the existing file.
        self._files(5)
        _r, data, asked = await call(
            "upload_file", {"local_path": self.path, "remote_name": "f0003.gcode.3mf", "confirm": True}
        )
        self.assertIn("'f0003.gcode'", data.get("refused", ""), data)
        self.assertIn("overwrites", data["refused"])
        self.assertEqual(asked, [])

    def test_stored_names(self) -> None:
        self.assertEqual(server.upload_stored_names("a.GCODE.3mf"), ("a.GCODE.3mf", "a.GCODE"))
        self.assertEqual(server.upload_stored_names("a.gcode"), ("a.gcode",))
        self.assertEqual(server.upload_stored_names("a.3mf"), ("a.3mf",))

    async def test_upload_refused_when_overwrite_cannot_be_excluded(self) -> None:
        self._files(200)  # f0170.gcode exists on the printer but is beyond the entries read
        _r, data, asked = await call("upload_file", {"local_path": self.path, "confirm": True})
        self.assertIn("incomplete", data.get("refused", ""), data)
        self.assertIn("overwrite", data["refused"])
        self.assertEqual(asked, [])

    async def test_start_of_unlisted_file_explains_why(self) -> None:
        self._files(200)
        _r, data, asked = await call("start_print", {"filename": "f0170.gcode", "confirm": True})
        self.assertIn("incomplete", data.get("refused", ""), data)
        self.assertEqual(asked, [])
        self.assertEqual(self.printer.actions(), [])
        # A file among the entries read starts normally.
        _r, data, _ = await call("start_print", {"filename": "f0003.gcode", "confirm": True})
        self.assertEqual(data["outcome"], "accepted", data)

    async def test_firmware_ignoring_pages_with_a_full_page_is_incomplete(self) -> None:
        self.scenario.ignore_paging = True
        self._files(80)  # the printer always repeats the first 50
        listing = await self.printer.list_files("/")
        self.assertEqual(len(listing), 50)
        self.assertFalse(listing.complete)
        self._files(30)
        listing = await self.printer.list_files("/")
        self.assertEqual(len(listing), 30)
        self.assertTrue(listing.complete)


if __name__ == "__main__":
    unittest.main()
