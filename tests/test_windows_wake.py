from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from logistics.windows_wake import WindowsWakeError, stop_windows_wake_task


class WindowsWakeTests(unittest.TestCase):
    def _files(self) -> tuple[str, str]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        identity = Path(temporary.name) / "identity"
        known_hosts = Path(temporary.name) / "known_hosts"
        identity.write_text("private", encoding="utf-8")
        known_hosts.write_text("host", encoding="utf-8")
        return str(identity), str(known_hosts)

    def test_stops_running_task_with_encoded_powershell(self) -> None:
        identity, known_hosts = self._files()
        calls = []

        def runner(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(returncode=0, stdout="stopped\r\n", stderr="")

        stopped = stop_windows_wake_task(
            host="203.0.113.50",
            user="Administrator",
            identity_file=identity,
            known_hosts_file=known_hosts,
            runner=runner,
        )

        self.assertTrue(stopped)
        self.assertIn("StrictHostKeyChecking=yes", calls[0][0])
        remote_command = calls[0][0][-1]
        encoded = remote_command.rsplit(" ", 1)[-1]
        script = base64.b64decode(encoded).decode("utf-16le")
        self.assertIn("Get-ScheduledTask", script)
        self.assertIn("Logistics UPS Nightly Wake", script)
        self.assertIn("Stop-ScheduledTask", script)
        self.assertEqual(calls[0][1]["timeout"], 30)
        self.assertEqual(calls[0][1]["encoding"], "utf-8")
        self.assertEqual(calls[0][1]["errors"], "replace")

    def test_already_stopped_is_success_without_claiming_stop(self) -> None:
        identity, known_hosts = self._files()

        def runner(_args, **_kwargs):
            return SimpleNamespace(
                returncode=0, stdout="already_stopped\r\n", stderr=""
            )

        self.assertFalse(
            stop_windows_wake_task(
                host="203.0.113.50",
                identity_file=identity,
                known_hosts_file=known_hosts,
                runner=runner,
            )
        )

    def test_nonzero_remote_exit_is_an_error(self) -> None:
        identity, known_hosts = self._files()

        def runner(_args, **_kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="denied")

        with self.assertRaisesRegex(WindowsWakeError, "退出 1"):
            stop_windows_wake_task(
                host="203.0.113.50",
                identity_file=identity,
                known_hosts_file=known_hosts,
                runner=runner,
            )


if __name__ == "__main__":
    unittest.main()
