import os
import re
import signal
import socket
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests import isolation  # Imported first: keeps the tests off DayWright's own data.
from backend.app import desktop
from backend.app.config import MODEL_LIBRARY_VARIABLE, PROJECT_ROOT, RUNNER_VARIABLE, load_settings
from backend.app.desktop import CLIENT_VARIABLE, SESSION_COOKIE, SESSION_PATH, TOKEN_VARIABLE, listen, prepare
from backend.app.llama_runtime import stop_orphans
from backend.app.model_gateway import ModelGateway
from backend.tests.test_api import Located

SECRET = "f" * 64
BINARY = Path("/opt/homebrew/bin/llama-server")


def desktop_client(folder: Path) -> TestClient:
    """A service with one API route and a built interface, prepared the way the desktop app runs it."""
    (folder / "index.html").write_text("<!doctype html><title>DayWright interface</title>")
    app = FastAPI()

    @app.get("/api/health")
    def health():
        """The one API route: the service is up."""
        return {"status": "ok"}

    prepare(app, SECRET, folder)
    return TestClient(app, base_url="http://127.0.0.1:8425")


class SessionGateTests(unittest.TestCase):
    def test_refuses_the_interface_and_api_without_the_session(self):
        with tempfile.TemporaryDirectory() as folder:
            client = desktop_client(Path(folder))
            self.assertEqual(client.get("/api/health").status_code, 403)
            self.assertEqual(client.get("/").status_code, 403)
            client.cookies.set(SESSION_COOKIE, "not-the-secret")
            self.assertEqual(client.get("/api/health").status_code, 403)

    def test_refuses_a_wrong_launch_secret_without_a_cookie(self):
        with tempfile.TemporaryDirectory() as folder:
            response = desktop_client(Path(folder)).get(
                f"{SESSION_PATH}?token=not-the-secret", follow_redirects=False
            )
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("set-cookie", response.headers)

    def test_launch_secret_opens_a_private_session_for_the_interface_and_api(self):
        with tempfile.TemporaryDirectory() as folder:
            client = desktop_client(Path(folder))
            response = client.get(f"{SESSION_PATH}?token={SECRET}", follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/")
            cookie = response.headers["set-cookie"]
            self.assertIn(f"{SESSION_COOKIE}={SECRET}", cookie)
            self.assertIn("HttpOnly", cookie)
            self.assertIn("SameSite=lax", cookie)
            self.assertIn("DayWright interface", client.get("/").text)
            self.assertEqual(client.get("/api/health").json(), {"status": "ok"})

    def test_the_session_always_opens_the_interface_and_passes_no_view_on(self):
        with tempfile.TemporaryDirectory() as folder:
            client = desktop_client(Path(folder))
            for view in ("menubar", "https://example.com"):
                response = client.get(f"{SESSION_PATH}?token={SECRET}&view={view}", follow_redirects=False)
                self.assertEqual((response.status_code, response.headers["location"]), (303, "/"), view)
                self.assertIn(f"{SESSION_COOKIE}={SECRET}", response.headers["set-cookie"])


class ListenTests(unittest.TestCase):
    def test_uses_the_preferred_port_when_it_is_free(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]
        with listen(free_port) as listener:
            self.assertEqual(listener.getsockname(), ("127.0.0.1", free_port))

    def test_moves_to_another_loopback_port_when_the_preferred_one_is_taken(self):
        with socket.socket() as holder:
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            taken_port = holder.getsockname()[1]
            with listen(taken_port) as listener:
                address, port = listener.getsockname()
                self.assertEqual(address, "127.0.0.1")
                self.assertNotEqual(port, taken_port)


class PackagingTests(unittest.TestCase):
    def test_the_frozen_service_holds_the_data_files_its_packages_read(self):
        script = (PROJECT_ROOT / "scripts" / "build-desktop-service.sh").read_text()
        # python-docx reads its own default styles for a Word file without any, from docx/parts/../templates: both
        # folders have to be there on disk.
        for collected in ("--collect-all sqlite_vec", "--collect-data faster_whisper", "--collect-data docx",
                          '--add-data "$docx/parts:docx/parts"'):
            self.assertIn(collected, script)

    def test_the_locked_list_holds_every_package_named_with_its_version_and_checksums(self):
        backend = PROJECT_ROOT / "backend"
        locked = re.findall(r"^([\w.-]+)==(\S+)(?: ;[^\\]*)? \\\n((?:    --hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)",
                            (backend / "requirements-lock.txt").read_text(), re.MULTILINE)
        versions = {name: version for name, version, _ in locked}
        self.assertEqual(len(versions), len(re.findall(r"^\w[^=\n]*==", (backend / "requirements-lock.txt").read_text(), re.MULTILINE)))
        named = re.findall(r"^([\w.-]+)==(\S+)$", "\n".join((backend / name).read_text() for name in (
            "requirements.txt", "requirements-desktop.txt")), re.MULTILINE)
        self.assertGreater(len(named), 1)
        for name, version in named:
            self.assertEqual(versions.get(name), version, name)
        script = (PROJECT_ROOT / "scripts" / "build-desktop-service.sh").read_text()
        self.assertIn("--require-hashes -r backend/requirements-lock.txt", script)


class ModelFolderTests(unittest.TestCase):
    def test_the_desktop_service_never_reads_a_development_models_folder_or_runner(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Path(folder)
            (client / "index.html").write_text("")
            environment = {TOKEN_VARIABLE: "secret", CLIENT_VARIABLE: str(client),
                           MODEL_LIBRARY_VARIABLE: str(client / "AI-Models"), RUNNER_VARIABLE: str(client / "llama-server")}
            with (patch.dict("os.environ", environment), patch("backend.app.desktop.prepare"),
                  patch("backend.app.desktop._open_listener") as listening, patch("backend.app.desktop.uvicorn.Server"),
                  patch("backend.app.desktop._announce_when_started"), patch("backend.app.desktop._exit_when_shell_closes")):
                listening.return_value.getsockname.return_value = ("127.0.0.1", 8431)
                desktop.main()
                self.assertIsNone(os.environ.get(MODEL_LIBRARY_VARIABLE))
                self.assertEqual((load_settings().model_library, load_settings().llama_binary), (None, None))


class ModelServerRecordTests(unittest.TestCase):
    def test_records_a_started_server_until_it_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            binary = root / "llama-server"
            model = root / "chat.gguf"
            binary.write_bytes(b"test")
            model.write_bytes(b"test")
            runtime = root / "runtime"
            gateway = ModelGateway(replace(load_settings(), runtime_directory=runtime), Located(binary, chat=model))
            with (
                patch("backend.app.llama_runtime.subprocess.Popen") as popen,
                patch("backend.app.llama_runtime.open_local") as health,
            ):
                popen.return_value.poll.return_value = None
                popen.return_value.pid = 4242
                health.return_value.__enter__.return_value = object()
                self.assertTrue(gateway.start(timeout=0.1)["running"])
                self.assertEqual((runtime / "4242").read_text(encoding="utf-8"), str(binary), "with the runner it came from")
                gateway.stop()
            self.assertFalse((runtime / "4242").exists())

    def sweep(self, listing: str):
        """Sweep one record for process 4242 while `ps` reports `listing` for it."""
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            (runtime / "4242").write_text(str(BINARY), encoding="utf-8")
            with (
                patch("backend.app.llama_runtime.subprocess.run") as process_listing,
                patch("backend.app.llama_runtime.os.kill") as kill,
            ):
                process_listing.return_value.stdout = listing
                stop_orphans(runtime)
            return kill, list(runtime.iterdir())

    def test_stops_a_recorded_server_whose_service_is_gone(self):
        kill, records = self.sweep(f"    1 {BINARY} --model /models/chat.gguf --port 50000\n")
        kill.assert_called_once_with(4242, signal.SIGTERM)
        self.assertEqual(records, [])

    def test_leaves_a_server_whose_service_is_still_running(self):
        kill, records = self.sweep(f"  812 {BINARY} --model /models/chat.gguf --port 50000\n")
        kill.assert_not_called()
        self.assertEqual(records, [])

    def test_leaves_a_reused_process_id_alone(self):
        kill, records = self.sweep("    1 /usr/libexec/another-program --model elsewhere\n")
        kill.assert_not_called()
        self.assertEqual(records, [])

    def test_forgets_a_record_whose_process_has_exited(self):
        kill, records = self.sweep("")
        kill.assert_not_called()
        self.assertEqual(records, [])


if __name__ == "__main__":
    unittest.main()
