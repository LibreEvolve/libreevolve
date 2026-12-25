"""An httpx transport whose in-flight requests can be aborted per worker thread.

Closing an httpx client, or even its connection pool, does not wake a thread
blocked reading a response: the SDK call keeps waiting until its own timeout.
This module wraps httpcore's public ``NetworkBackend`` seam. Every network
stream records which thread is currently reading or writing it, and
:meth:`AbortableNetworkBackend.abort_thread` then:

* force-closes the sockets that thread is using right now (shutdown, detach
  and a real close, see
  :func:`~libreevolve.llm.live_cancellation.force_close_socket`), and
* makes that thread's later reads and writes fail at once, until
  :meth:`~AbortableNetworkBackend.release_thread`.

Other threads' requests on the same client are untouched. The client stays
usable: httpcore drops the broken connection and opens a new one for the next
request.

Scope and honesty: this covers sync httpx clients that use the default
connection pool. These are the OpenAI, Anthropic and Ollama SDK clients that
the adapters build for themselves. A request routed through an environment
proxy uses httpx's own proxy transport and is not covered; it falls back to
local cancellation, and its ``worker_joined`` may then be false. Aborting
locally never proves that the provider stopped work or did not bill it.
"""

from __future__ import annotations

import functools
import importlib
import threading
import urllib.request
from typing import Any

from libreevolve.llm.live_cancellation import force_close_socket

ABORTABLE_TRANSPORT_POLICY = "libreevolve.abortable_httpx_transport.v1"
# httpx flavour -> its httpcore. Recent OpenAI/Anthropic SDKs build on the
# ``httpx2``/``httpcore2`` fork; Ollama and older SDKs use ``httpx``/``httpcore``.
# A transport only works with a client of the same flavour.
HTTPX_FLAVOURS = {"httpx": "httpcore", "httpx2": "httpcore2"}


def _core_module(flavour: str) -> Any:
    return importlib.import_module(HTTPX_FLAVOURS[flavour])


def httpx_flavour_of(client_class: object) -> str | None:
    """The httpx flavour (``httpx`` or ``httpx2``) a client class derives from."""
    if not isinstance(client_class, type):
        return None
    for base in client_class.__mro__:
        root = base.__module__.split(".")[0]
        if root in HTTPX_FLAVOURS:
            return root
    return None


class _ThreadRegistry:
    """Which streams each thread is using, and which threads are aborted."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active: dict[int, set[Any]] = {}
        self.aborted: set[int] = set()


class AbortableNetworkBackend:
    """Wraps an httpcore network backend so per-thread I/O can be aborted.

    It implements :class:`~libreevolve.llm.live_cancellation.AttemptAborter`.
    It is built lazily from httpcore, so importing this module never needs the
    optional ``[providers]`` dependencies.
    """

    def __init__(self, inner: Any, *, flavour: str = "httpx") -> None:
        self._inner = inner
        self._core_name = HTTPX_FLAVOURS[flavour]
        self._registry = _ThreadRegistry()
        self.aborted_sockets = 0

    # -- AttemptAborter ----------------------------------------------------

    def abort_thread(self, thread_ident: int) -> None:
        registry = self._registry
        with registry.lock:
            registry.aborted.add(thread_ident)
            streams = list(registry.active.get(thread_ident, ()))
        for stream in streams:
            sock = stream.get_extra_info("socket")
            if sock is not None and force_close_socket(sock):
                self.aborted_sockets += 1

    def release_thread(self, thread_ident: int) -> None:
        registry = self._registry
        with registry.lock:
            registry.aborted.discard(thread_ident)
            registry.active.pop(thread_ident, None)

    # -- httpcore NetworkBackend -------------------------------------------

    def connect_tcp(self, *args: Any, **kwargs: Any) -> Any:
        self._raise_if_aborted()
        return self._wrap(self._inner.connect_tcp(*args, **kwargs))

    def connect_unix_socket(self, *args: Any, **kwargs: Any) -> Any:
        self._raise_if_aborted()
        return self._wrap(self._inner.connect_unix_socket(*args, **kwargs))

    def _wrap(self, stream: Any) -> Any:
        return _stream_class(self._core_name)(stream, self._registry)

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)

    def _raise_if_aborted(self) -> None:
        with self._registry.lock:
            aborted = threading.get_ident() in self._registry.aborted
        if aborted:
            raise importlib.import_module(self._core_name).ConnectError(
                "request aborted by cancellation"
            )


@functools.lru_cache(maxsize=None)
def _stream_class(core_name: str) -> type:
    """Build the ``NetworkStream`` subclass for one httpcore flavour, once."""
    httpcore = importlib.import_module(core_name)

    class AbortableStream(httpcore.NetworkStream):  # type: ignore[misc,name-defined]
        def __init__(self, wrapped: Any, registry: _ThreadRegistry) -> None:
            self._wrapped = wrapped
            self._registry = registry

        def _io(self, operation: Any, *args: Any) -> Any:
            registry = self._registry
            me = threading.get_ident()
            with registry.lock:
                if me in registry.aborted:
                    raise httpcore.ReadError("request aborted by cancellation")
                registry.active.setdefault(me, set()).add(self)
            try:
                return operation(*args)
            finally:
                with registry.lock:
                    streams = registry.active.get(me)
                    if streams is not None:
                        streams.discard(self)
                        if not streams:
                            registry.active.pop(me, None)

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            return self._io(self._wrapped.read, max_bytes, timeout)

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            self._io(self._wrapped.write, buffer, timeout)

        def close(self) -> None:
            self._wrapped.close()

        def start_tls(self, *args: Any, **kwargs: Any) -> Any:
            upgraded = self._io(lambda: self._wrapped.start_tls(*args, **kwargs))
            return AbortableStream(upgraded, self._registry)

        def get_extra_info(self, info: str) -> Any:
            return self._wrapped.get_extra_info(info)

    return AbortableStream


def build_abortable_transport(
    flavour: str = "httpx",
    **transport_kwargs: Any,
) -> tuple[Any, AbortableNetworkBackend] | None:
    """Return ``(<flavour>.HTTPTransport, aborter)``, or ``None`` if unsupported.

    ``None`` means the httpx flavour or its httpcore is not installed, or the
    transport's pool no longer exposes the network-backend seam. Callers then
    keep the SDK's default client and rely on local cancellation only.
    """
    if flavour not in HTTPX_FLAVOURS:
        return None
    try:
        httpx_module = importlib.import_module(flavour)
        core = _core_module(flavour)
    except ImportError:
        return None
    transport = httpx_module.HTTPTransport(**transport_kwargs)
    pool = getattr(transport, "_pool", None)
    if not isinstance(pool, core.ConnectionPool) or not hasattr(pool, "_network_backend"):
        return None
    aborter = AbortableNetworkBackend(pool._network_backend, flavour=flavour)
    pool._network_backend = aborter
    return transport, aborter


def abortable_sdk_http_client(sdk: Any) -> tuple[Any, AbortableNetworkBackend] | None:
    """Build ``sdk.DefaultHttpxClient(transport=...)`` with an abortable transport.

    Used by the OpenAI and Anthropic adapters for clients they build
    themselves. Returns ``None``, which keeps the SDK's own client unchanged,
    when:

    * the SDK has no ``DefaultHttpxClient`` (for example offline fakes);
    * the transport seam is unavailable; or
    * any proxy is configured in the environment. An explicit httpx transport
      disables httpx's environment-proxy support, and that must not change
      silently.
    """
    factory = getattr(sdk, "DefaultHttpxClient", None)
    flavour = httpx_flavour_of(factory)
    if flavour is None or environment_proxies_configured():
        return None
    limits = getattr(sdk, "DEFAULT_CONNECTION_LIMITS", None)
    built = build_abortable_transport(
        flavour, **({"limits": limits} if limits is not None else {})
    )
    if built is None:
        return None
    transport, aborter = built
    return factory(transport=transport), aborter


def environment_proxies_configured() -> bool:
    """Whether ``HTTP(S)_PROXY``-style settings would apply to SDK requests."""
    proxies = urllib.request.getproxies()
    return any(key != "no" for key in proxies)


def abortable_httpx_transport() -> tuple[Any, AbortableNetworkBackend] | None:
    """An abortable ``httpx.HTTPTransport`` for SDKs that accept ``transport=``.

    Used by the Ollama adapter, whose SDK passes extra keyword arguments to
    ``httpx.Client``. Returns ``None`` under the same conditions as
    :func:`abortable_sdk_http_client`.
    """
    if environment_proxies_configured():
        return None
    return build_abortable_transport("httpx")
