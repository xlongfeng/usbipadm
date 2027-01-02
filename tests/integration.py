import json
import os
import pathlib
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

PROGRAM = sys.argv.pop(1)
SCAN_DRIVER = sys.argv.pop(1)
BUILD_DIR = sys.argv.pop(1)

FAKE_USBIP = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys
import time

root = pathlib.Path(os.environ["FAKE_ROOT"])
args = sys.argv[1:]
with (root / "calls").open("a") as out:
    out.write(json.dumps(args) + "\\n")
if (root / "block").exists():
    (root / "child_pid").write_text(str(os.getpid()))
    time.sleep(60)
if args[0] == "list":
    if os.environ.get("REAL_USBIP"):
        os.execv(os.environ["REAL_USBIP"], [os.environ["REAL_USBIP"], "--tcp-port",
                 os.environ["REAL_PORT"]] + args)
    if (root / "list_message").exists():
        sys.stderr.write((root / "list_message").read_text())
    if (root / "list_failure").exists():
        sys.exit(1)
    sys.stdout.write((root / "listing").read_text())
elif args[0] == "attach":
    if args[-1] == "--busid=1-2" and (root / "attach_failure").exists():
        sys.exit(1)
    if (root / "track_attachments").exists():
        busid = args[-1].split("=", 1)[1]
        local_port = "01" if busid == "1-2" else "02"
        if not (root / "defer_port").exists():
            with (root / "ports").open("a") as out:
                out.write("Port " + local_port + ": <Port in Use> at Full Speed\\n"
                          "       vendor : product (1a86:7523)\\n"
                          "       7-2 -> usbip://127.0.0.1:3240/" + busid + "\\n"
                          "           -> remote bus/dev 001/002\\n")
        if (root / "hold_attach").exists():
            (root / "attached_pending").touch()
            while not (root / "release_attach").exists():
                time.sleep(0.02)
elif args[0] == "port":
    if (root / "port_failure").exists():
        sys.exit(1)
    sys.stdout.write((root / "ports").read_text())
elif args[0] == "detach":
    if (root / "detach_failure").exists():
        sys.exit(1)
else:
    sys.exit(2)
"""

LISTING = """Exportable USB devices
======================
 - 127.0.0.1
        1-2: vendor : product (1a86:7523)
           : /sys/devices/usb1/1-2
           : (Defined at Interface level) (00/00/00)
           :  0 - interface
      2-1.3: another : device (1234:5678)
           : /sys/devices/usb2/2-1.3
"""

EMPTY_PORTS = "Imported USB devices\n====================\n"
PORT = """Port 00: <Port in Use> at Full Speed(12Mbps)
       Future Technology Devices International, Ltd : FT232 Serial (UART) IC (0403:6001)
       7-1 -> usbip://{host}:{port}/{busid}
           -> remote bus/dev 002/001
"""


class Integration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name)
        (self.root / "usbip").write_text(FAKE_USBIP)
        (self.root / "usbip").chmod(0o755)
        (self.root / "listing").write_text(LISTING)
        (self.root / "ports").write_text(EMPTY_PORTS)
        self.config = self.root / "usbipadm.conf"
        self.config.write_text("remote=127.0.0.1\ninterval=1\n")
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.root) + os.pathsep + self.env.get("PATH", "")
        self.env["FAKE_ROOT"] = str(self.root)
        self.args = [PROGRAM, "--config", str(self.config)]

    def tearDown(self):
        self.temp.cleanup()

    def calls(self):
        path = self.root / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def scan(self):
        return subprocess.run([SCAN_DRIVER, str(self.config)], env=self.env, capture_output=True,
                              text=True, timeout=10)

    def wait_for(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("timed out waiting for expected activity")

    def test_once_option_is_not_supported(self):
        help_result = subprocess.run([PROGRAM, "--help"], capture_output=True, text=True, timeout=5)
        self.assertEqual(help_result.returncode, 0)
        self.assertNotIn("--once", help_result.stdout)
        result = subprocess.run([PROGRAM, "--once"], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid option", result.stderr)

    def test_example_config_is_usable(self):
        example = pathlib.Path(__file__).resolve().parents[1] / "usbipadm.conf"
        result = subprocess.run([SCAN_DRIVER, str(example)], env=self.env, capture_output=True,
                                text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["list", "--remote=10.0.2.2"], self.calls())

    def test_install_config_and_preserve_existing(self):
        stage = self.root / "stage"
        env = self.env.copy()
        env["DESTDIR"] = str(stage)
        command = ["cmake", "--install", BUILD_DIR]
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = stage / "etc" / "usbipadm.conf"
        source = pathlib.Path(__file__).resolve().parents[1] / "usbipadm.conf"
        self.assertEqual(installed.read_text(), source.read_text())
        licenses = list(stage.rglob("LICENSE"))
        self.assertEqual(len(licenses), 1)
        self.assertEqual(licenses[0].read_text(), source.with_name("LICENSE").read_text())
        installed.write_text("remote=existing-host\ninterval=7\n")
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(installed.read_text(), "remote=existing-host\ninterval=7\n")
        installed.unlink()
        target = stage / "missing-config"
        installed.symlink_to(target)
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(installed.is_symlink())
        self.assertFalse(target.exists())

    def test_attaches_every_listed_device(self):
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usbipadm: attached 127.0.0.1/1-2 product (1a86:7523)\n", result.stderr)
        self.assertIn("usbipadm: attached 127.0.0.1/2-1.3 device (1234:5678)\n", result.stderr)
        self.assertEqual(self.calls(), [
            ["port"],
            ["list", "--remote=127.0.0.1"],
            ["attach", "--remote=127.0.0.1", "--busid=1-2"],
            ["attach", "--remote=127.0.0.1", "--busid=2-1.3"],
        ])

    def test_empty_and_unrecognized_output(self):
        (self.root / "listing").write_text("")
        self.assertEqual(self.scan().returncode, 0)
        self.assertEqual(len(self.calls()), 2)
        (self.root / "listing").write_text("Unexpected listing\n")
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unrecognized", result.stderr)

    def test_attach_failure_does_not_skip_other_devices(self):
        (self.root / "attach_failure").touch()
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("attach 1-2 failed", result.stderr)
        self.assertEqual(self.calls()[-1][-1], "--busid=2-1.3")

    def test_list_failure_and_invalid_config(self):
        (self.root / "list_failure").touch()
        self.assertNotEqual(self.scan().returncode, 0)
        self.assertEqual(len(self.calls()), 2)
        self.config.write_text("remote=127.0.0.1\ninterval=0\n")
        self.assertNotEqual(self.scan().returncode, 0)
        self.assertEqual(len(self.calls()), 2)

    def test_interval_upper_bound(self):
        (self.root / "listing").write_text("")
        self.config.write_text("remote=127.0.0.1\ninterval=10\n")
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        for value in ("11", "999999999999999999999999999999"):
            with self.subTest(interval=value):
                self.config.write_text(f"remote=127.0.0.1\ninterval={value}\n")
                result = self.scan()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("interval must be an integer from 1 to 10", result.stderr)

    def test_ipv6_and_arguments_are_not_shell_commands(self):
        self.config.write_text("remote=::1\ninterval=1\n")
        (self.root / "listing").write_text(LISTING.replace("127.0.0.1", "::1"))
        self.assertEqual(self.scan().returncode, 0)
        self.assertEqual(len(self.calls()), 4)
        self.assertEqual(self.calls()[2], ["attach", "--remote=::1", "--busid=1-2"])
        self.config.write_text("remote=$(touch;bad)\n")
        (self.root / "listing").write_text("")
        self.assertEqual(self.scan().returncode, 0)
        self.assertEqual(self.calls()[-1], ["list", "--remote=$(touch;bad)"])
        self.assertFalse((self.root / "bad").exists())

    def test_skip_already_attached_device(self):
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="127.0.0.1", port=3240, busid="1-2"))
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usbipadm: attached 127.0.0.1/1-2 FT232 Serial (UART) IC (0403:6001)\n", result.stderr)
        self.assertEqual(self.calls(), [
            ["port"], ["list", "--remote=127.0.0.1"],
            ["attach", "--remote=127.0.0.1", "--busid=2-1.3"],
        ])

    def test_multiple_imported_device_descriptions(self):
        serial = PORT.format(host="127.0.0.1", port=3240, busid="2-1")
        ethernet = PORT.format(host="127.0.0.1", port=3240, busid="6-3").replace(
            "Future Technology Devices International, Ltd : FT232 Serial (UART) IC (0403:6001)",
            "ASIX Electronics Corp. : AX88179 Gigabit Ethernet (0b95:1790)")
        (self.root / "ports").write_text(EMPTY_PORTS + serial + ethernet)
        (self.root / "listing").write_text("")
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usbipadm: attached 127.0.0.1/2-1 FT232 Serial (UART) IC (0403:6001)\n", result.stderr)
        self.assertIn("usbipadm: attached 127.0.0.1/6-3 AX88179 Gigabit Ethernet (0b95:1790)\n", result.stderr)

    def test_missing_product_description(self):
        port = PORT.format(host="127.0.0.1", port=3240, busid="2-1")
        port = port.replace("       Future Technology Devices International, Ltd : "
                            "FT232 Serial (UART) IC (0403:6001)\n", "")
        (self.root / "ports").write_text(EMPTY_PORTS + port)
        (self.root / "listing").write_text("")
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usbipadm: attached 127.0.0.1/2-1\n", result.stderr)

    def test_retains_description_if_later_port_scan_omits_it(self):
        port = PORT.format(host="127.0.0.1", port=3240, busid="2-1")
        (self.root / "ports").write_text(EMPTY_PORTS + port)
        (self.root / "listing").write_text("")
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: ["list", "--remote=127.0.0.1"] in self.calls())
                missing = port.replace("       Future Technology Devices International, Ltd : "
                                       "FT232 Serial (UART) IC (0403:6001)\n", "")
                (self.root / "ports").write_text(EMPTY_PORTS + missing)
                self.wait_for(lambda: sum(c == ["list", "--remote=127.0.0.1"] for c in self.calls()) >= 2)
                (self.root / "ports").write_text(EMPTY_PORTS)
                self.wait_for(lambda: "usbipadm: detached 127.0.0.1/2-1 "
                              "FT232 Serial (UART) IC (0403:6001)\n" in log.read_text())
            finally:
                process.terminate()
                self.assertEqual(process.wait(timeout=5), 0)

    def test_device_is_attached_after_port_disappears(self):
        (self.root / "listing").write_text(LISTING.replace(
            "      2-1.3: another : device (1234:5678)\n           : /sys/devices/usb2/2-1.3\n", ""))
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="127.0.0.1", port=3240, busid="1-2"))
        self.assertEqual(self.scan().returncode, 0)
        self.assertFalse(any(c[0] == "attach" for c in self.calls()))
        (self.root / "ports").write_text(EMPTY_PORTS)
        self.assertEqual(self.scan().returncode, 0)
        self.assertEqual(self.calls()[-1], ["attach", "--remote=127.0.0.1", "--busid=1-2"])

    def test_alias_and_ipv6_addresses_match(self):
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="localhost", port=3240, busid="1-2"))
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(["attach", "--remote=127.0.0.1", "--busid=1-2"], self.calls())
        self.config.write_text("remote=::1\ninterval=1\n")
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="0:0:0:0:0:0:0:1", port=3240, busid="1-2"))
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(["attach", "--remote=::1", "--busid=1-2"], self.calls())

    def test_same_busid_on_different_server_or_port_is_available(self):
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="127.0.0.2", port=3240, busid="1-2"))
        self.assertEqual(self.scan().returncode, 0)
        self.assertIn(["attach", "--remote=127.0.0.1", "--busid=1-2"], self.calls())
        (self.root / "calls").unlink()
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="127.0.0.1", port=3241, busid="1-2"))
        self.assertEqual(self.scan().returncode, 0)
        self.assertIn(["attach", "--remote=127.0.0.1", "--busid=1-2"], self.calls())

    def test_unknown_or_unreadable_port_prevents_attach(self):
        (self.root / "ports").write_text(EMPTY_PORTS + "Port 00: <Port in Use> at Full Speed\n"
                                         " 7-1 -> unknown host, remote port and remote busid\n")
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot identify", result.stderr)
        self.assertEqual(self.calls(), [["port"]])
        (self.root / "port_failure").touch()
        result = self.scan()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("usbip port failed", result.stderr)
        self.assertFalse(any(c[0] == "attach" for c in self.calls()))

    def test_suppress_only_no_exportable_devices_message(self):
        (self.root / "listing").write_text("")
        (self.root / "list_message").write_text(
            "usbip: info: no exportable devices found on 127.0.0.1\n"
            "usbip: error: another diagnostic\n")
        result = self.scan()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("no exportable devices found", result.stderr)
        self.assertIn("usbip: error: another diagnostic", result.stderr)

    def test_reports_detach_of_device_attached_before_start(self):
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="127.0.0.1", port=3240, busid="2-1"))
        (self.root / "listing").write_text("")
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: ["list", "--remote=127.0.0.1"] in self.calls())
                self.assertEqual(log.read_text().count(
                    "usbipadm: attached 127.0.0.1/2-1 FT232 Serial (UART) IC (0403:6001)\n"), 1)
                self.assertNotIn("detached", log.read_text())
                (self.root / "list_failure").touch()
                (self.root / "ports").write_text(EMPTY_PORTS)
                detached = "usbipadm: detached 127.0.0.1/2-1 FT232 Serial (UART) IC (0403:6001)\n"
                self.wait_for(lambda: detached in log.read_text())
                self.wait_for(lambda: sum(c == ["port"] for c in self.calls()) >= 3)
                self.assertEqual(log.read_text().count(detached), 1)
                self.assertEqual(log.read_text().count(
                    "usbipadm: attached 127.0.0.1/2-1 FT232 Serial (UART) IC (0403:6001)\n"), 1)
            finally:
                process.terminate()
                self.assertEqual(process.wait(timeout=5), 0)

    def test_port_failure_does_not_report_detachment(self):
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="127.0.0.1", port=3240, busid="2-1"))
        (self.root / "listing").write_text("")
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: ["list", "--remote=127.0.0.1"] in self.calls())
                (self.root / "port_failure").touch()
                (self.root / "ports").write_text(EMPTY_PORTS)
                self.wait_for(lambda: "usbip port failed" in log.read_text())
                self.assertNotIn("detached", log.read_text())
                (self.root / "port_failure").unlink()
                self.wait_for(lambda: "usbipadm: detached 127.0.0.1/2-1 FT232 Serial (UART) IC (0403:6001)\n"
                              in log.read_text())
            finally:
                process.terminate()
                self.assertEqual(process.wait(timeout=5), 0)

    def test_daemon_keeps_startup_config(self):
        (self.root / "listing").write_text("")
        (self.root / "track_attachments").touch()
        process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            self.wait_for(lambda: ["list", "--remote=127.0.0.1"] in self.calls())
            self.config.write_text("remote=other-host\ninterval=10\n")
            (self.root / "listing").write_text(LISTING)
            self.wait_for(lambda: any(c == ["attach", "--remote=127.0.0.1", "--busid=2-1.3"]
                                      for c in self.calls()))
            self.config.unlink()
            previous = sum(c == ["list", "--remote=127.0.0.1"] for c in self.calls())
            self.wait_for(lambda: sum(c == ["list", "--remote=127.0.0.1"] for c in self.calls()) > previous)
            self.assertFalse(any("--remote=other-host" in c for c in self.calls()))
        finally:
            process.terminate()
            self.assertEqual(process.wait(timeout=5), 0)

    def test_default_and_packaged_scan_intervals(self):
        (self.root / "listing").write_text("")
        self.config.write_text("remote=127.0.0.1\n")
        packaged = pathlib.Path(__file__).resolve().parents[1] / "usbipadm.conf"
        for config, remote in ((self.config, "127.0.0.1"), (packaged, "10.0.2.2")):
            with self.subTest(config=config):
                log = self.root / "calls"
                if log.exists():
                    log.unlink()
                process = subprocess.Popen([PROGRAM, "--config", str(config)], env=self.env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    self.wait_for(lambda: ["list", f"--remote={remote}"] in self.calls())
                    time.sleep(2)
                    self.assertEqual(sum(c == ["list", f"--remote={remote}"] for c in self.calls()), 1)
                    self.wait_for(lambda: sum(c == ["list", f"--remote={remote}"]
                                              for c in self.calls()) >= 2, timeout=4)
                finally:
                    process.terminate()
                    self.assertEqual(process.wait(timeout=5), 0)

    def test_daemon_rejects_invalid_startup_config(self):
        self.config.write_text("remote=127.0.0.1\ninterval=0\n")
        result = subprocess.run(self.args, env=self.env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("interval must be", result.stderr)
        self.assertEqual(self.calls(), [])
        self.config.unlink()
        result = subprocess.run(self.args, env=self.env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot read", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_shutdown_terminates_running_usbip(self):
        (self.root / "block").touch()
        process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        try:
            self.wait_for(lambda: (self.root / "child_pid").exists())
            pid = int((self.root / "child_pid").read_text())
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=5), 0)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)

    def test_shutdown_detaches_only_owned_devices(self):
        (self.root / "track_attachments").touch()
        (self.root / "ports").write_text(EMPTY_PORTS + PORT.format(host="127.0.0.1", port=3240, busid="2-1"))
        (self.root / "listing").write_text(LISTING.split("      2-1.3:")[0])
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: "usbipadm: attached 127.0.0.1/1-2 product" in log.read_text())
                process.terminate()
                self.assertEqual(process.wait(timeout=8), 0)
                self.assertEqual([c for c in self.calls() if c[0] == "detach"], [["detach", "--port=01"]])
                self.assertIn("usbipadm: detached 127.0.0.1/1-2 product (1a86:7523)", log.read_text())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_shutdown_during_attach_waits_and_cleans_up(self):
        (self.root / "track_attachments").touch()
        (self.root / "hold_attach").touch()
        (self.root / "listing").write_text(LISTING.split("      2-1.3:")[0])
        process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.wait_for(lambda: (self.root / "attached_pending").exists())
            process.terminate()
            time.sleep(0.3)
            self.assertIsNone(process.poll())
            (self.root / "release_attach").touch()
            self.assertEqual(process.wait(timeout=8), 0)
            self.assertEqual([c for c in self.calls() if c[0] == "detach"], [["detach", "--port=01"]])
        finally:
            if process.poll() is None:
                (self.root / "release_attach").touch()
                process.kill()
                process.wait(timeout=5)

    def test_shutdown_detach_failure_returns_error(self):
        (self.root / "track_attachments").touch()
        (self.root / "detach_failure").touch()
        (self.root / "listing").write_text(LISTING.split("      2-1.3:")[0])
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: "usbipadm: attached 127.0.0.1/1-2 product" in log.read_text())
                process.terminate()
                self.assertNotEqual(process.wait(timeout=8), 0)
                self.assertIn("usbipadm: detach 1-2: usbip detach failed", log.read_text())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_shutdown_waits_for_new_port_to_appear(self):
        (self.root / "track_attachments").touch()
        (self.root / "defer_port").touch()
        (self.root / "listing").write_text(LISTING.split("      2-1.3:")[0])
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: "usbipadm: attached 127.0.0.1/1-2 product" in log.read_text())
                process.terminate()
                self.wait_for(lambda: sum(c == ["port"] for c in self.calls()) >= 2)
                (self.root / "ports").write_text(EMPTY_PORTS +
                    PORT.replace("Port 00:", "Port 01:").format(host="127.0.0.1", port=3240, busid="1-2"))
                self.assertEqual(process.wait(timeout=8), 0)
                self.assertEqual([c for c in self.calls() if c[0] == "detach"], [["detach", "--port=01"]])
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_shutdown_port_failure_returns_error(self):
        (self.root / "track_attachments").touch()
        (self.root / "listing").write_text(LISTING.split("      2-1.3:")[0])
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: "usbipadm: attached 127.0.0.1/1-2 product" in log.read_text())
                (self.root / "port_failure").touch()
                process.terminate()
                self.assertNotEqual(process.wait(timeout=8), 0)
                self.assertIn("shutdown cleanup: usbip port failed", log.read_text())
                self.assertFalse(any(c[0] == "detach" for c in self.calls()))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    def test_shutdown_does_not_detach_reused_port(self):
        (self.root / "track_attachments").touch()
        (self.root / "listing").write_text(LISTING.split("      2-1.3:")[0])
        log = self.root / "log"
        with log.open("w") as stream:
            process = subprocess.Popen(self.args, env=self.env, stdout=subprocess.DEVNULL, stderr=stream)
            try:
                self.wait_for(lambda: sum(c == ["port"] for c in self.calls()) >= 2)
                self.wait_for(lambda: sum(c == ["list", "--remote=127.0.0.1"] for c in self.calls()) >= 2)
                (self.root / "ports").write_text(EMPTY_PORTS +
                    PORT.replace("Port 00:", "Port 02:").format(host="127.0.0.1", port=3240, busid="1-2"))
                process.terminate()
                self.assertEqual(process.wait(timeout=8), 0)
                self.assertFalse(any(c[0] == "detach" for c in self.calls()))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)

    @unittest.skipUnless(shutil.which("usbip"), "system usbip utility not installed")
    def test_real_usbip_remote_listing(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)
        port = listener.getsockname()[1]
        errors = []

        def serve():
            try:
                with listener.accept()[0] as conn:
                    request = b""
                    while len(request) < 8:
                        chunk = conn.recv(8 - len(request))
                        if not chunk:
                            raise EOFError("short request")
                        request += chunk
                    if request != struct.pack("!HHI", 0x0111, 0x8005, 0):
                        raise ValueError(f"unexpected request: {request!r}")
                    dev = struct.pack("!256s32sIIIHHHBBBBBB", b"/sys/devices/usb1/1-2",
                                      b"1-2", 1, 2, 3, 0x1a86, 0x7523,
                                      0x0100, 0, 0, 0, 1, 1, 1)
                    conn.sendall(struct.pack("!HHII", 0x0111, 5, 0, 1) + dev + b"\0" * 4)
            except Exception as exc:
                errors.append(exc)
            finally:
                listener.close()

        thread = threading.Thread(target=serve)
        thread.start()
        self.env["REAL_USBIP"] = shutil.which("usbip")
        self.env["REAL_PORT"] = str(port)
        try:
            result = self.scan()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.calls()[-1], ["attach", "--remote=127.0.0.1", "--busid=1-2"])
        finally:
            thread.join(timeout=6)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    @unittest.skipUnless(shutil.which("usbip"), "system usbip utility not installed")
    def test_real_usbip_empty_listing_is_quiet(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5)
        self.env["REAL_USBIP"] = shutil.which("usbip")
        self.env["REAL_PORT"] = str(listener.getsockname()[1])
        errors = []

        def serve():
            try:
                with listener.accept()[0] as conn:
                    request = b""
                    while len(request) < 8:
                        chunk = conn.recv(8 - len(request))
                        if not chunk:
                            raise EOFError("short request")
                        request += chunk
                    conn.sendall(struct.pack("!HHII", 0x0111, 5, 0, 0))
            except Exception as exc:
                errors.append(exc)
            finally:
                listener.close()

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            result = self.scan()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("no exportable devices found", result.stderr)
        finally:
            thread.join(timeout=6)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
