"""Protocol, transport, and UI integration checks without external hardware."""
import os
import socket
import sys
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from connections import StreamBackend, TelnetProtocol
from main import HostProfileDialog, MainWindow, TerminalWidget


class TelnetProtocolTests(unittest.TestCase):
    def test_fragmented_commands_negotiate_once_and_preserve_data(self):
        sent = []
        protocol = TelnetProtocol(sent.append)
        packet = b"hello\xff\xfb\x01\xff\xfb\x01\xff\xfd\x18\xff\xfa\x18\x01\xff\xf0!\xff\xff"
        result = b"".join(protocol.feed(bytes([byte])) for byte in packet)
        self.assertEqual(result, b"hello!\xff")
        self.assertEqual(sent, [b"\xff\xfd\x01", b"\xff\xfb\x18", b"\xff\xfa\x18\x00xterm\xff\xf0"])

    def test_resize_escapes_iac_and_stops_after_disable(self):
        sent = []
        protocol = TelnetProtocol(sent.append)
        protocol.resize(255, 30)
        self.assertFalse(sent)
        protocol.feed(b"\xff\xfd\x1f")
        self.assertEqual(sent[-1], b"\xff\xfa\x1f\x00\xff\xff\x00\x1e\xff\xf0")
        protocol.feed(b"\xff\xfe\x1f")
        count = len(sent)
        protocol.resize(100, 40)
        self.assertEqual(len(sent), count)
        protocol.feed(b"\xff\xfd\x1f")
        self.assertEqual(sent[-1], b"\xff\xfa\x1f\x00\x64\x00\x28\xff\xf0")

    def test_unknown_options_refused_without_negotiation_loop(self):
        sent = []
        protocol = TelnetProtocol(sent.append)
        protocol.feed(b"\xff\xfb\x63\xff\xfb\x63\xff\xfd\x62\xff\xfd\x62")
        self.assertEqual(sent, [b"\xff\xfe\x63", b"\xff\xfc\x62"])

    def test_nvt_and_binary_modes(self):
        protocol = TelnetProtocol(lambda data: None)
        self.assertEqual(protocol.feed(b"a\r"), b"a\r")
        self.assertEqual(protocol.feed(b"\x00b\r\n"), b"b\r\n")
        self.assertEqual(protocol.encode(b"a\rb\n\xff"), b"a\r\x00b\r\n\xff\xff")
        protocol.feed(b"\xff\xfd\x00\xff\xfb\x00")
        self.assertEqual(protocol.encode(b"\r\n\xff"), b"\r\n\xff\xff")
        self.assertEqual(protocol.feed(b"\r\x00"), b"\r\x00")


class ConnectionIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def wait_for(self, condition, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.005)
        self.fail("Timed out waiting for transport")

    def track(self, backend):
        def cleanup():
            backend.close()
            if backend.thread:
                backend.thread.join(6)
            self.app.processEvents()
        self.addCleanup(cleanup)
        return backend

    def test_telnet_real_socket_split_utf8_paste_negotiation_and_disconnect(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0)); listener.listen(); listener.settimeout(2)
            backend = self.track(StreamBackend({"type": "telnet", "host": "127.0.0.1", "port": listener.getsockname()[1]}))
            received, closed, errors = [], [], []
            backend.data.connect(received.append); backend.closed.connect(lambda: closed.append(True)); backend.error.connect(errors.append)
            backend.resize(100, 30)
            backend.start()
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(2)
                peer.sendall(b"\xff\xfd\x1f\xff\xfd\x18\xff\xfa\x18\x01\xff\xf0\xe2")
                time.sleep(0.02)
                peer.sendall(b"\x82\xac Ready\r\n")
                self.wait_for(lambda: "Ready" in "".join(received))
                self.assertEqual("".join(received), "€ Ready\r\n")
                backend.write("help\r")
                reply = b""
                while b"help\r\n" not in reply:
                    reply += peer.recv(4096)
                self.assertIn(b"\xff\xfa\x1f\x00\x64\x00\x1e\xff\xf0", reply)
                self.assertIn(b"\xff\xfa\x18\x00xterm\xff\xf0", reply)
            self.wait_for(lambda: bool(closed))
            self.assertEqual(errors, [])
            self.assertEqual(len(closed), 1)

    @unittest.skipUnless(os.name == "posix", "requires a POSIX virtual serial port")
    def test_serial_virtual_port_reads_writes_and_closes(self):
        import pty
        import select
        master, slave = pty.openpty()
        self.addCleanup(os.close, master); self.addCleanup(os.close, slave)
        backend = self.track(StreamBackend({"type": "serial", "device": os.ttyname(slave), "baudrate": 9600, "line_ending": "LF"}))
        received, connected, closed, errors = [], [], [], []
        backend.data.connect(received.append); backend.connected.connect(lambda: connected.append(True))
        backend.closed.connect(lambda: closed.append(True)); backend.error.connect(errors.append)
        backend.start()
        self.wait_for(lambda: bool(connected) or bool(errors))
        self.assertEqual(errors, [])
        os.write(master, b"UART ready\r\n")
        self.wait_for(lambda: "UART ready" in "".join(received))
        backend.write("status\r")
        self.assertTrue(select.select([master], [], [], 2)[0])
        self.assertEqual(os.read(master, 4096), b"status\n")
        backend.close()
        self.wait_for(lambda: bool(closed))
        self.assertEqual(errors, [])

    def test_bluetooth_uses_serial_with_configured_flow_and_control_lines(self):
        profile = {"type": "bluetooth", "device": "COM8", "baudrate": 19200, "bytesize": 7,
                   "parity": "E", "stopbits": 2, "flow_control": "rtscts", "dtr": False, "rts": False}
        with patch("serial.Serial") as serial:
            backend = StreamBackend(profile)
            backend._open()
            self.assertEqual(serial.call_args.kwargs["baudrate"], 19200)
            self.assertTrue(serial.call_args.kwargs["rtscts"])
            self.assertFalse(serial.return_value.dtr)
            self.assertFalse(serial.return_value.rts)
            self.assertEqual(serial.return_value.port, "COM8")
            serial.return_value.open.assert_called_once()

    def test_failed_connection_emits_error_and_closed(self):
        backend = self.track(StreamBackend({"type": "serial", "device": "missing"}))
        errors, closed = [], []
        backend.error.connect(errors.append); backend.closed.connect(lambda: closed.append(True))
        with patch.object(backend, "_open", side_effect=OSError("port busy")):
            backend.start()
            self.wait_for(lambda: bool(closed))
        self.assertIn("port busy", errors[0])
        self.assertTrue(backend.stop.is_set())

    def test_profiles_show_relevant_fields_and_round_trip(self):
        for kind in ("ssh", "serial", "bluetooth", "telnet"):
            profile = {"type": kind, "name": "test", "device": "COM9", "host": "router", "username": "admin", "port": 2323,
                       "parity": "O", "flow_control": "xonxoff", "stopbits": 1.5, "dtr": False}
            dialog = HostProfileDialog(profile)
            result = dialog.profile()
            for key, value in profile.items():
                self.assertEqual(result[key], value, key)
            self.assertEqual(dialog.username.isHidden(), kind != "ssh")
            self.assertEqual(dialog.baudrate.isHidden(), kind not in ("serial", "bluetooth"))
            dialog.deleteLater()
        dialog = HostProfileDialog({"type": "telnet"})
        self.assertEqual(dialog.port.value(), 23)
        self.assertEqual(dialog.line_ending.currentText(), "CRLF")
        dialog.deleteLater()

    def test_serial_paste_does_not_send_bracketed_paste_and_old_close_is_ignored(self):
        terminal = TerminalWidget()
        first = StreamBackend({"type": "serial"})
        second = StreamBackend({"type": "serial"})
        terminal.set_backend(first)
        terminal.set_backend(second, reset=False)
        first.closed.emit()
        self.assertTrue(terminal._session_active)
        QApplication.clipboard().setText("help\n")
        with patch.object(second, "write") as write:
            terminal.paste_to_terminal()
            write.assert_called_once_with("help\n")
        terminal.close_backend(); terminal.deleteLater()

    def test_saved_connections_route_and_restart_without_ssh_or_remote_tools(self):
        # Isolate configuration and credential access from the user's profile.
        with patch("main.HostStore") as store, patch("main.CredentialStore") as credentials:
            store.return_value.terminal_settings.return_value = {}
            store.return_value.file_browser_settings.return_value = {}
            store.return_value.command_groups.return_value = []
            store.return_value.load.return_value = []
            window = MainWindow()
            self.addCleanup(window.close)
            for kind in ("serial", "bluetooth", "telnet"):
                profile = {"type": kind, "name": kind, "device": "COM8", "host": "router", "port": 23}
                window.host_profiles = [profile]
                with patch.object(window, "selected_host_index", return_value=0), patch.object(window, "start_stream") as start:
                    window.connect_selected_host()
                    start.assert_called_once_with(profile)
                with patch.object(StreamBackend, "start"):
                    window.start_stream(profile)
                    terminal = window.active_session()
                    backend = terminal.backend
                    backend.connected.emit()
                    self.assertEqual(window.mode, kind)
                    self.assertTrue(window.cpu_status.isEnabled() is False)
                    self.assertFalse(window.transfer_button.isEnabled())
                    self.assertEqual(window.file_stack.currentWidget(), window.local_file_page)
                    backend.closed.emit()
                    window.restart_terminal_widget(terminal)
                    self.assertEqual(terminal.mode, kind + "-connecting")
                    self.assertIsInstance(terminal.backend, StreamBackend)
                    backend.closed.emit()  # Late delivery from previous worker.
                    self.assertTrue(terminal._session_active)
                    window.close_terminal_widget(terminal)
            credentials.return_value.get.assert_not_called()
