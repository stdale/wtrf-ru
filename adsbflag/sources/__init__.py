"""Message sources.  Every source pushes Frame/Decoded items to a callback.

Source URIs (``--source``):

  sdr[:INDEX]              built-in demodulator on an RTL-SDR (needs numpy + librtlsdr)
  rtl_adsb[:INDEX]         run librtlsdr's ``rtl_adsb`` tool and read its output
  readsb[:INDEX]           use readsb on localhost:30005, starting it on RTL-SDR #INDEX if it isn't running
  rtltcp://HOST[:1234]     I/Q from an rtl_tcp server (Pi, Android "RTL-SDR driver" app)
  beast://HOST[:30005]     Beast binary feed from dump1090/readsb
  raw://HOST[:30002]       AVR text feed from dump1090/readsb
  sbs://HOST[:30003]       BaseStation CSV feed from dump1090/readsb
  file:PATH                replay a recording (raw/AVR, CSV, SBS, Beast binary, or .iq/.cu8/.bin I/Q)
  sim[:SEED]               built-in simulated traffic (no hardware, for demos)
"""

from __future__ import annotations

import logging
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
from typing import Callable

from .formats import BeastDecoder, Decoded, Frame, parse_text_line

log = logging.getLogger(__name__)

Emit = Callable[[Frame | Decoded], None]


class Source:
    name = "source"

    def run(self, emit: Emit, stop: threading.Event) -> None:  # pragma: no cover - interface
        raise NotImplementedError


# --------------------------------------------------------------------------- network


class NetworkSource(Source):
    def __init__(self, host: str, port: int, fmt: str, reconnect_delay: float = 5.0) -> None:
        self.host, self.port, self.fmt = host, port, fmt
        self.reconnect_delay = reconnect_delay
        self.name = f"{fmt}://{host}:{port}"

    def run(self, emit: Emit, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                with socket.create_connection((self.host, self.port), timeout=10) as sock:
                    sock.settimeout(1.0)
                    log.info("connected to %s", self.name)
                    self._pump(sock, emit, stop)
            except OSError as exc:
                log.warning("%s: %s (retrying in %.0fs)", self.name, exc, self.reconnect_delay)
            stop.wait(self.reconnect_delay)

    def _pump(self, sock: socket.socket, emit: Emit, stop: threading.Event) -> None:
        beast = BeastDecoder() if self.fmt == "beast" else None
        pending = b""
        while not stop.is_set():
            try:
                data = sock.recv(65536)
            except socket.timeout:
                continue
            if not data:
                log.warning("%s: connection closed", self.name)
                return
            ts = time.time()
            if beast is not None:
                for fr in beast.feed(data):
                    fr.timestamp = ts
                    emit(fr)
                continue
            pending += data
            *lines, pending = pending.split(b"\n")
            for line in lines:
                item = parse_text_line(line.decode("ascii", "ignore"))
                if item is not None:
                    item.timestamp = item.timestamp or ts
                    emit(item)


# --------------------------------------------------------------------------- rtl_adsb


class SubprocessSource(Source):
    """Run an external decoder that prints AVR lines (``*...;``) on stdout."""

    def __init__(self, cmd: list[str]) -> None:
        self.cmd = cmd
        self.name = " ".join(cmd)

    def run(self, emit: Emit, stop: threading.Event) -> None:
        exe = shutil.which(self.cmd[0])
        if exe is None:
            raise RuntimeError(f"{self.cmd[0]} not found on PATH (macOS: brew install librtlsdr)")
        proc = subprocess.Popen([exe, *self.cmd[1:]], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, bufsize=1)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if stop.is_set():
                    break
                item = parse_text_line(line)
                if item is not None:
                    item.timestamp = time.time()
                    emit(item)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


# --------------------------------------------------------------------------- readsb


class ReadsbSource(Source):
    """Decode with readsb (much lighter than the Python demodulator on small ARM boards).

    If something already serves Beast on ``host:port`` (a readsb/dump1090 service) it is used as is; otherwise
    ``readsb --device-type rtlsdr`` is started on the dongle and stopped again on exit.
    """

    def __init__(self, device: str = "0", gain: float | str = "max", ppm: int = 0, port: int = 30005,
                 exe: str = "readsb") -> None:
        self.device, self.gain, self.ppm, self.port, self.exe = device, gain, ppm, port, exe
        self.name = f"readsb (rtlsdr {device}, beast :{port})"

    def command(self, exe: str) -> list[str]:
        gain = {"max": "49.6", "auto": "auto"}.get(str(self.gain), str(self.gain))
        cmd = [exe, "--device-type", "rtlsdr", "--device", str(self.device), "--gain", gain,
               "--net", "--net-bo-port", str(self.port), "--net-ro-port", "0", "--net-sbs-port", "0",
               "--net-bi-port", "0", "--net-ri-port", "0", "--quiet"]
        if self.ppm:
            cmd += ["--ppm", str(self.ppm)]
        return cmd

    def _listening(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                return True
        except OSError:
            return False

    def run(self, emit: Emit, stop: threading.Event) -> None:
        proc = None
        if self._listening():
            log.info("readsb/dump1090 already serving Beast on :%d, using it", self.port)
        else:
            exe = shutil.which(self.exe) or (self.exe if os.path.exists(self.exe) else None)
            if exe is None:
                raise RuntimeError("readsb not found (see docs/CARDPUTER_ZERO.md), or use --source rtl_adsb")
            cmd = self.command(exe)
            log.info("starting %s", " ".join(cmd))
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            for _ in range(40):
                if self._listening() or proc.poll() is not None:
                    break
                stop.wait(0.25)
            if proc.poll() is not None:
                err = (proc.stderr.read() if proc.stderr else "").strip().splitlines()[-3:]
                raise RuntimeError(f"readsb exited ({proc.returncode}): {' | '.join(err)}")
        try:
            NetworkSource("127.0.0.1", self.port, "beast", reconnect_delay=2.0).run(emit, stop)
        finally:
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


# --------------------------------------------------------------------------- native SDR


class RtlSdrSource(Source):
    def __init__(self, index: int = 0, gain: float | str = "max", ppm: int = 0) -> None:
        self.index, self.gain, self.ppm = index, gain, ppm
        self.name = f"sdr:{index}"
        self.stats: dict = {}

    def run(self, emit: Emit, stop: threading.Event) -> None:
        from .demod import Demodulator  # numpy needed only here
        from .rtlsdr import RtlSdr

        sdr = RtlSdr(self.index, self.gain, self.ppm)
        log.info("opened %s, gain %s dB", sdr.name, getattr(sdr, "gain", self.gain))
        blocks: queue.Queue = queue.Queue(maxsize=64)

        def reader() -> None:
            try:
                while not stop.is_set():
                    data = sdr.read()
                    ts = time.time()
                    try:
                        blocks.put_nowait((ts, data))
                    except queue.Full:
                        self.stats["dropped_blocks"] = self.stats.get("dropped_blocks", 0) + 1
            except Exception as exc:  # noqa: BLE001
                log.error("SDR read failed: %s", exc)
                stop.set()
            finally:
                blocks.put(None)

        t = threading.Thread(target=reader, name="rtlsdr-reader", daemon=True)
        t.start()
        demod = Demodulator()
        try:
            while True:
                item = blocks.get()
                if item is None:
                    break
                ts, data = item
                for msg_hex, rssi, _ in demod.feed_iq_bytes(data):
                    emit(Frame(msg_hex, ts, rssi))
                self.stats.update(demod.stats)
        finally:
            stop.set()
            t.join(timeout=2)
            sdr.close()


class RtlTcpSource(Source):
    """I/Q samples from an ``rtl_tcp`` server (e.g. a Raspberry Pi, or the Android
    "RTL-SDR driver" app), demodulated locally."""

    def __init__(self, host: str, port: int = 1234, gain: float | str = "max", ppm: int = 0) -> None:
        self.host, self.port, self.gain, self.ppm = host, port, gain, ppm
        self.name = f"rtltcp://{host}:{port}"

    @staticmethod
    def _cmd(sock: socket.socket, cmd: int, value: int) -> None:
        sock.sendall(bytes([cmd]) + (value & 0xFFFFFFFF).to_bytes(4, "big"))

    def run(self, emit: Emit, stop: threading.Event) -> None:
        from .demod import Demodulator

        while not stop.is_set():
            try:
                with socket.create_connection((self.host, self.port), timeout=10) as sock:
                    header = b""
                    while len(header) < 12:
                        chunk = sock.recv(12 - len(header))
                        if not chunk:
                            raise OSError("closed during header")
                        header += chunk
                    if header[:4] != b"RTL0":
                        raise OSError("not an rtl_tcp server")
                    self._cmd(sock, 0x02, 2_000_000)
                    self._cmd(sock, 0x01, 1_090_000_000)
                    if self.ppm:
                        self._cmd(sock, 0x05, self.ppm)
                    if self.gain == "auto":
                        self._cmd(sock, 0x03, 0)
                        self._cmd(sock, 0x08, 1)
                    else:
                        self._cmd(sock, 0x03, 1)
                        self._cmd(sock, 0x08, 0)
                        self._cmd(sock, 0x04, int(float(496 if self.gain == "max" else float(self.gain) * 10)))
                    log.info("connected to %s", self.name)
                    sock.settimeout(1.0)
                    demod = Demodulator()
                    pending = b""
                    while not stop.is_set():
                        try:
                            data = sock.recv(262144)
                        except socket.timeout:
                            continue
                        if not data:
                            break
                        data = pending + data
                        cut = len(data) - (len(data) % 2)
                        pending = data[cut:]
                        ts = time.time()
                        for msg_hex, rssi, _ in demod.feed_iq_bytes(data[:cut]):
                            emit(Frame(msg_hex, ts, rssi))
            except OSError as exc:
                log.warning("%s: %s (retrying)", self.name, exc)
            stop.wait(5)


# --------------------------------------------------------------------------- files

_IQ_EXT = (".iq", ".cu8", ".bin", ".raw")


class FileSource(Source):
    """Replay a recording.  ``speed`` 1.0 = real time, 0 = as fast as possible."""

    def __init__(self, path: str, speed: float = 0.0) -> None:
        self.path, self.speed = path, speed
        self.name = f"file:{path}"

    def run(self, emit: Emit, stop: threading.Event) -> None:
        if self.path.lower().endswith(_IQ_EXT):
            return self._run_iq(emit, stop)
        with open(self.path, "rb") as f:
            head = f.read(4096)
        if head[:1] == b"\x1a":
            return self._run_beast(emit, stop)
        return self._run_text(emit, stop)

    def _pace(self, ts: float | None, state: dict, stop: threading.Event) -> None:
        if not self.speed or ts is None:
            return
        if "t0" not in state:
            state["t0"], state["w0"] = ts, time.time()
            return
        due = state["w0"] + (ts - state["t0"]) / self.speed
        delay = due - time.time()
        if delay > 0:
            stop.wait(delay)

    def _run_text(self, emit: Emit, stop: threading.Event) -> None:
        state: dict = {}
        with open(self.path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if stop.is_set():
                    return
                item = parse_text_line(line)
                if item is None:
                    continue
                self._pace(item.timestamp, state, stop)
                if item.timestamp is None:
                    item.timestamp = time.time()
                emit(item)

    def _run_beast(self, emit: Emit, stop: threading.Event) -> None:
        dec = BeastDecoder()
        with open(self.path, "rb") as f:
            while not stop.is_set():
                chunk = f.read(65536)
                if not chunk:
                    return
                for fr in dec.feed(chunk):
                    fr.timestamp = time.time()
                    emit(fr)

    def _run_iq(self, emit: Emit, stop: threading.Event) -> None:
        from .demod import SAMPLE_RATE, Demodulator

        demod = Demodulator()
        start = os.path.getmtime(self.path) - os.path.getsize(self.path) / 2 / SAMPLE_RATE
        with open(self.path, "rb") as f:
            while not stop.is_set():
                chunk = f.read(512 * 1024)
                if not chunk:
                    return
                for msg_hex, rssi, sample in demod.feed_iq_bytes(chunk):
                    emit(Frame(msg_hex, start + sample / SAMPLE_RATE, rssi))


# --------------------------------------------------------------------------- factory


def open_source(uri: str, *, gain: float | str = "max", ppm: int = 0, speed: float = 0.0) -> Source:
    def host_port(rest: str, default: int) -> tuple[str, int]:
        rest = rest.strip("/")
        if ":" in rest:
            h, p = rest.rsplit(":", 1)
            return h or "localhost", int(p)
        return rest or "localhost", default

    if uri == "sdr" or uri.startswith("sdr:"):
        idx = int(uri.split(":", 1)[1]) if ":" in uri else 0
        return RtlSdrSource(idx, gain, ppm)
    if uri == "rtl_adsb" or uri.startswith("rtl_adsb:"):
        idx = uri.split(":", 1)[1] if ":" in uri else "0"
        cmd = ["rtl_adsb", "-d", idx]
        if gain not in ("max", "auto"):
            cmd += ["-g", str(gain)]
        if ppm:
            cmd += ["-p", str(ppm)]
        return SubprocessSource(cmd)
    if uri == "readsb" or uri.startswith("readsb:"):
        return ReadsbSource(uri.split(":", 1)[1] if ":" in uri else "0", gain, ppm)
    if uri.startswith("rtltcp://"):
        h, p = host_port(uri[9:], 1234)
        return RtlTcpSource(h, p, gain, ppm)
    for scheme, default in (("beast", 30005), ("raw", 30002), ("sbs", 30003)):
        if uri.startswith(scheme + "://"):
            h, p = host_port(uri[len(scheme) + 3:], default)
            return NetworkSource(h, p, scheme)
    if uri.startswith("file:"):
        return FileSource(uri[5:], speed)
    if uri == "sim" or uri.startswith("sim:"):
        from ..simulate import SimSource

        seed = int(uri.split(":", 1)[1]) if ":" in uri else 1
        return SimSource(seed=seed, speed=speed or 1.0)
    if os.path.exists(uri):
        return FileSource(uri, speed)
    raise ValueError(f"Unknown source: {uri!r}")


__all__ = ["Frame", "Decoded", "Source", "open_source", "NetworkSource", "FileSource", "RtlSdrSource",
           "SubprocessSource", "RtlTcpSource", "ReadsbSource"]
