"""Serial and Telnet transports. BLE is deliberately not supported."""
import codecs
import queue
import socket
import threading

from PySide6.QtCore import QObject, Signal


class TelnetProtocol:
    """Incremental RFC 854 parser, with terminal type and window size options."""
    IAC, WILL, WONT, DO, DONT, SB, SE = 255, 251, 252, 253, 254, 250, 240

    def __init__(self, send):
        self.send = send
        self.state = "data"
        self.command = None
        self.sub = bytearray()
        self.local = set()
        self.remote = set()
        self.rejected_local = set()
        self.rejected_remote = set()
        self.size = (80, 24)
        self.pending_cr = False

    @staticmethod
    def escape(data):
        return data.replace(b"\xff", b"\xff\xff")

    def resize(self, cols, rows):
        self.size = (max(1, min(65535, cols)), max(1, min(65535, rows)))
        if 31 in self.local:
            payload = b"".join(n.to_bytes(2, "big") for n in self.size)
            self.send(b"\xff\xfa\x1f" + self.escape(payload) + b"\xff\xf0")

    def negotiate(self, command, option):
        if command == self.DO:
            if option in (0, 3, 24, 31):
                if option not in self.local:
                    self.local.add(option)
                    self.send(bytes((255, self.WILL, option)))
                    if option == 31:
                        self.resize(*self.size)
            elif option not in self.rejected_local:
                self.rejected_local.add(option)
                self.send(bytes((255, self.WONT, option)))
        elif command == self.WILL:
            if option in (0, 1, 3):
                if option not in self.remote:
                    self.remote.add(option)
                    self.send(bytes((255, self.DO, option)))
            elif option not in self.rejected_remote:
                self.rejected_remote.add(option)
                self.send(bytes((255, self.DONT, option)))
        elif command == self.DONT:
            self.rejected_local.discard(option)
            if option in self.local:
                self.local.remove(option)
                self.send(bytes((255, self.WONT, option)))
        elif command == self.WONT:
            self.rejected_remote.discard(option)
            if option in self.remote:
                self.remote.remove(option)
                self.send(bytes((255, self.DONT, option)))

    def feed(self, packet):
        output = bytearray()
        for value in packet:
            if self.state == "data":
                if value == 255:
                    self.state = "iac"
                else:
                    # NVT represents a literal CR as CR NUL, including across packets.
                    if self.pending_cr and value == 0 and 0 not in self.remote:
                        self.pending_cr = False
                        continue
                    output.append(value)
                    self.pending_cr = value == 13
            elif self.state == "iac":
                if value == 255:
                    output.append(255)
                    self.pending_cr = False
                    self.state = "data"
                elif value in (self.DO, self.DONT, self.WILL, self.WONT):
                    self.command = value
                    self.state = "option"
                elif value == self.SB:
                    self.sub.clear()
                    self.state = "sub"
                else:
                    self.state = "data"
            elif self.state == "option":
                self.negotiate(self.command, value)
                self.state = "data"
            elif self.state == "sub":
                if value == 255:
                    self.state = "sub_iac"
                elif len(self.sub) < 4096:
                    self.sub.append(value)
            elif self.state == "sub_iac":
                if value == self.SE:
                    if self.sub == b"\x18\x01" and 24 in self.local:
                        self.send(b"\xff\xfa\x18\x00xterm\xff\xf0")
                    self.state = "data"
                elif value == 255:
                    if len(self.sub) < 4096:
                        self.sub.append(255)
                    self.state = "sub"
                else:
                    self.state = "sub"
        return bytes(output)

    def encode(self, data):
        if 0 not in self.local:
            data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\r\x00").replace(b"\n", b"\r\n")
        return self.escape(data)


class StreamBackend(QObject):
    data = Signal(str)
    closed = Signal()
    error = Signal(str)
    connected = Signal()
    shell_ready = Signal()

    def __init__(self, profile, parent=None):
        super().__init__(parent)
        self.profile = dict(profile)
        self.stop = threading.Event()
        self.outgoing = queue.Queue(maxsize=256)
        self.transport = None
        self.thread = None
        self.protocol = None
        self.size = (80, 24)
        self._size_lock = threading.Lock()
        self._size_dirty = False

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def resize(self, cols, rows):
        with self._size_lock:
            self.size = (cols, rows)
            self._size_dirty = True

    def write(self, text):
        if self.stop.is_set():
            return
        ending = {"CR": "\r", "LF": "\n", "CRLF": "\r\n"}.get(self.profile.get("line_ending", "CRLF" if self.profile["type"] == "telnet" else "CR"), "\r")
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", ending)
        try:
            payload = text.encode(self.profile.get("encoding", "utf-8"))
            self.outgoing.put_nowait(payload)
        except (UnicodeError, queue.Full) as exc:
            self.error.emit(f"Could not queue terminal input: {exc}")
            return
        if self.profile.get("local_echo", False):
            self.data.emit(text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n"))

    def close(self):
        self.stop.set()
        # Worker owns closing the handle; its reads and writes have bounded timeouts.

    def _open(self):
        p = self.profile
        if p["type"] == "telnet":
            transport = socket.create_connection((p["host"], int(p.get("port", 23))), timeout=5)
            transport.settimeout(0.05)
            self.protocol = TelnetProtocol(transport.sendall)
            return transport
        import serial
        transport = serial.Serial(
            port=None, baudrate=int(p.get("baudrate", 115200)),
            bytesize=int(p.get("bytesize", 8)), parity=p.get("parity", "N"),
            stopbits=float(p.get("stopbits", 1)), timeout=0.05, write_timeout=1,
            xonxoff=p.get("flow_control") == "xonxoff",
            rtscts=p.get("flow_control") == "rtscts",
            dsrdtr=p.get("flow_control") == "dsrdtr")
        transport.dtr = p.get("dtr", True)
        transport.rts = p.get("rts", True)
        transport.port = p["device"]
        try:
            transport.open()
        except Exception:
            transport.close()
            raise
        return transport

    def _emit(self, name, *args):
        # A pending connection may finish after its parent window is destroyed.
        try:
            getattr(self, name).emit(*args)
        except RuntimeError:
            pass

    def _run(self):
        decoder = None
        try:
            decoder = codecs.getincrementaldecoder(self.profile.get("encoding", "utf-8"))(errors="replace")
            self.transport = self._open()
            if self.stop.is_set():
                return
            self._emit("connected")
            pending = memoryview(b"")
            while not self.stop.is_set():
                with self._size_lock:
                    size, dirty = self.size, self._size_dirty
                    self._size_dirty = False
                if self.protocol and dirty:
                    self.protocol.resize(*size)
                # Bound work per iteration so large pastes do not starve reads.
                for _ in range(16):
                    if self.stop.is_set():
                        break
                    if not pending:
                        try:
                            pending = memoryview(self.outgoing.get_nowait())
                        except queue.Empty:
                            break
                    # Small writes keep slow UARTs and flow-controlled devices
                    # from timing out simply because a user pasted a large block.
                    payload = bytes(pending[:256])
                    pending = pending[len(payload):]
                    if self.protocol:
                        self.transport.sendall(self.protocol.encode(payload))
                    else:
                        if self.transport.write(payload) != len(payload):
                            raise OSError("Serial write was incomplete")
                        break  # Give received serial data a turn after each write.
                if self.protocol:
                    try:
                        payload = self.transport.recv(4096)
                    except socket.timeout:
                        continue
                    if not payload:
                        break
                    payload = self.protocol.feed(payload)
                else:
                    payload = self.transport.read(min(4096, max(1, self.transport.in_waiting)))
                text = decoder.decode(payload)
                if text:
                    self._emit("data", text)
        except Exception as exc:
            if not self.stop.is_set():
                self._emit("error", f"Connection failed: {exc}")
        finally:
            self.stop.set()
            try:
                if self.transport is not None:
                    self.transport.close()
            finally:
                tail = decoder.decode(b"", final=True) if decoder else ""
                if tail:
                    self._emit("data", tail)
                self._emit("closed")
