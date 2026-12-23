"""The second barrier around a script: an audit hook in its child process.

`arm` cannot be undone. From then on the process may read only Python's own files, the
installed packages and this library, write only in its working folder, start no program but
Playwright's driver and reach no host but the allowed ones, never the browser's proxy. A
refusal raises, and is remembered, so that a script that catches it still fails. Names resolve
only to permitted addresses (`fetch.addresses`); a name with none is unreachable, not refused.

The hook sees what goes through Python. It does not see files opened by C libraries (lxml,
OpenSSL) or by the browser.
"""

from __future__ import annotations

import os
import socket
import sys
import sysconfig
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from lynxlib.fetch.addresses import in_domains, is_public, permitted

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_LISTS = frozenset({"os.listdir", "os.scandir"})
_CHANGES = frozenset(
    {
        "os.chmod",
        "os.chown",
        "os.link",
        "os.mkdir",
        "os.remove",
        "os.rename",
        "os.rmdir",
        "os.symlink",
        "os.truncate",
        "os.utime",
        "tempfile.mkdtemp",
        "tempfile.mkstemp",
    }
)
_PROCESSES = frozenset(
    {
        "_winapi.CreateProcess",
        "os.exec",
        "os.fork",
        "os.forkpty",
        "os.posix_spawn",
        "os.spawn",
        "os.startfile",
        "os.startfile/2",
        "os.system",
        "pty.spawn",
        "subprocess.Popen",
    }
)
_NEVER = frozenset({"os.chdir", "pickle.find_class", "sqlite3.connect", "webbrowser.open"})
_NAMES = frozenset({"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"})
_ADDRESSES = frozenset({"socket.connect", "socket.sendto", "socket.sendmsg"})

_driver = threading.local()  # set while this thread starts Playwright's driver
_barrier: _Barrier | None = None


def armed() -> bool:
    return _barrier is not None


def refusal() -> str | None:
    """What was first refused, if anything was."""
    return _barrier.refused if _barrier else None


@contextmanager
def starting_driver(folder: str) -> Iterator[None]:
    """Let this thread start a program from `folder`, and the loopback sockets asyncio makes."""
    _driver.folder = _real(folder)
    try:
        yield
    finally:
        _driver.folder = None


def arm(
    *,
    writable: Path,
    script: Path,
    domains: Sequence[str],
    private_hosts: Sequence[str] = (),
    proxy_port: int | None = None,
) -> None:
    global _barrier  # noqa: PLW0603
    if _barrier:
        raise RuntimeError("the barrier is armed already")
    _barrier = _Barrier(writable, script, domains, private_hosts, proxy_port)
    sys.dont_write_bytecode = True  # a late import must not try to write beside its source
    # The import system lists every entry it searches, the project folder among them.
    sys.path[:] = [p for p in sys.path if _barrier.installed(_real(p))]
    socket.getaddrinfo = _barrier.resolving(socket.getaddrinfo)
    sys.addaudithook(_barrier.check)


def _real(path: str) -> str:
    """The path with links followed, comparable as text."""
    return os.path.normcase(os.path.realpath(path)).removeprefix("\\\\?\\")


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(os.path.join(root, ""))


class _Barrier:
    def __init__(
        self,
        writable: Path,
        script: Path,
        domains: Sequence[str],
        private_hosts: Sequence[str],
        proxy_port: int | None,
    ) -> None:
        self.refused: str | None = None
        self._writable = _real(str(writable))
        self._script = _real(str(script))
        self._domains = tuple(domains)
        self._private = tuple(private_hosts)
        self._proxy_port = proxy_port
        self._addresses: set[str] = set()  # what the allowed names resolved to
        found = [sysconfig.get_path(n) for n in ("stdlib", "platstdlib", "purelib", "platlib")]
        found += [os.path.join(sys.base_prefix, "DLLs"), str(Path(__file__).parents[1])]
        found += [p for p in sys.path if p.endswith(("site-packages", "dist-packages", ".zip"))]
        self._roots = tuple({_real(p) for p in found})

    def installed(self, path: str) -> bool:
        return any(_under(path, root) for root in self._roots)

    def resolving(self, real: Any) -> Any:
        def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
            found = real(host, *args, **kwargs)  # the hook has judged the name by now
            name = host.decode() if isinstance(host, bytes) else str(host)
            if not self._loopback_for_driver(name):
                found = [i for i in found if permitted(name, i[4][0], self._private)]
                if not found:  # connecting goes by these, so there is no second lookup
                    raise socket.gaierror(f"{name} is not public")
            self._addresses.update(info[4][0] for info in found)
            return found

        return getaddrinfo

    def _refuse(self, event: str, what: object = "") -> None:
        message = f"refused at run time: {event} {str(what)[:200]}".rstrip()
        self.refused = self.refused or message
        raise PermissionError(message)

    def check(self, event: str, args: tuple[Any, ...]) -> None:
        if event == "open":
            path, mode, flags = args
            writes = bool(flags & _WRITE_FLAGS) or bool(mode and set(mode) & set("wax+"))
            self._path(event, path, writes)
        elif event in _LISTS:
            self._path(event, "." if args[0] is None else args[0], False)
        elif event in _CHANGES or event.startswith("shutil."):
            for value in args:
                if isinstance(value, str | bytes | os.PathLike):
                    self._path(event, value, True)
        elif event in _PROCESSES:
            self._process(event, args)
        elif event in _NEVER or event.startswith("ctypes."):
            self._refuse(event, args[:2])
        elif event in _NAMES:
            host = args[0].decode() if isinstance(args[0], bytes) else args[0]
            if not (self._allows(host) or self._loopback_for_driver(host)):
                self._refuse(event, host)
        elif event in _ADDRESSES:
            address = args[-1]
            host = address[0] if isinstance(address, tuple) else address
            known = isinstance(address, tuple) and (
                host in self._addresses
                or (self._allows(host) and permitted(host, host, self._private))
            )
            if known and address[1] == self._proxy_port and not is_public(host):
                known = False  # the proxy is for the browser
            if not (known or self._loopback_for_driver(host)):
                self._refuse(event, host)

    def _path(self, event: str, value: Any, writes: bool) -> None:
        if isinstance(value, int):  # a descriptor that is open already
            return
        raw = os.fsdecode(value)
        if os.path.normcase(raw) == os.path.normcase(os.devnull):
            return
        if raw.startswith(("\\\\", "//")):  # a share: even looking at it reaches its server
            self._refuse(event, raw)
        path = _real(raw)
        name = os.path.basename(path).partition(":")[0].rstrip(" .").lower()
        if name.startswith(".env"):
            self._refuse(event, raw)
        if _under(path, self._writable):
            return
        if writes or not (path == self._script or self.installed(path)):
            self._refuse(event, raw)

    def _process(self, event: str, args: tuple[Any, ...]) -> None:
        folder = getattr(_driver, "folder", None)
        if event == "_winapi.CreateProcess":  # its audited arguments are unreadable; the
            if not folder:  # `subprocess.Popen` event before it carries the command
                self._refuse(event)
            return
        command = args[0] if args else None
        if command is None and len(args) > 1:  # Windows names the program in the arguments
            command = args[1]
        if isinstance(command, list | tuple):
            command = command[0]
        program = os.fsdecode(command).lstrip('"') if command else ""
        if not (folder and os.path.normcase(program).startswith(os.path.join(folder, ""))):
            self._refuse(event, program)

    def _allows(self, host: object) -> bool:
        return isinstance(host, str) and in_domains(host, self._domains)

    def _loopback_for_driver(self, host: object) -> bool:
        return bool(getattr(_driver, "folder", None)) and host in ("127.0.0.1", "::1", "localhost")
