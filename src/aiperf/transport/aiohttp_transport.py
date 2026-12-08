"""Single-attempt HTTP with explicit targets, asset capabilities and bounded I/O."""

import asyncio
import hashlib
import json
import re
import socket
import ssl
from collections.abc import Awaitable, Callable, Mapping
from contextlib import ExitStack
from dataclasses import asdict, replace
from time import perf_counter
from types import MappingProxyType

import aiohttp

from aiperf.assets import AssetRecord, AssetStore
from aiperf.errors import AIperfError
from aiperf.requests.models import BodyKind, RequestBody, RequestStep
from aiperf.transport.models import (
    HttpResponseFacts,
    TargetPolicy,
    TransportError,
    TransportLimits,
)
from aiperf.transport.render import prepare_request

ChunkSink = Callable[[bytes], Awaitable[None]]
ChunkObserver = Callable[[bytes, float], Awaitable[None]]
_READ_CHUNK = 64 * 1024


class AiohttpTransport:
    """One request call, one network attempt; owns its session and all open files.

    No cookie jar, environmental proxy, redirects or automatic connection retry.
    The optional response sink receives raw decoded-body bytes; it must apply
    the caller's capture/redaction policy before publishing an artifact.
    """

    def __init__(
        self,
        *,
        target_policy: TargetPolicy,
        limits: TransportLimits,
        base_url: str | None = None,
        secrets: Mapping[str, str] | None = None,
        asset_store: AssetStore | None = None,
        assets: Mapping[str, AssetRecord] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if not isinstance(target_policy, TargetPolicy) or not isinstance(
            limits, TransportLimits
        ):
            raise TypeError("target_policy and limits must use validated models")
        if ssl_context is not None and (
            not isinstance(ssl_context, ssl.SSLContext)
            or ssl_context.verify_mode != ssl.CERT_REQUIRED
            or not ssl_context.check_hostname
        ):
            raise ValueError("TLS context must verify certificates and hostnames")
        secrets = secrets if secrets is not None else {}
        if not isinstance(secrets, Mapping) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in secrets.items()
        ):
            raise ValueError("secrets must be a mapping of strings")
        assets = assets if assets is not None else {}
        if not isinstance(assets, Mapping) or any(
            not isinstance(value, AssetRecord) or key != value.asset_id
            for key, value in assets.items()
        ):
            raise ValueError(
                "asset allowlist must map IDs to matching AssetRecord values"
            )
        if assets and not isinstance(asset_store, AssetStore):
            raise ValueError("asset store is required for asset references")
        self._target_policy = target_policy
        self._limits = limits
        self._base_url = base_url
        self._secrets = MappingProxyType(dict(secrets))
        self._assets = MappingProxyType(dict(assets))
        self._asset_store = asset_store
        self._ssl_context = ssl_context
        self._verified_assets: set[str] = set()
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    async def __aenter__(self) -> "AiohttpTransport":
        await self._get_session()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    @property
    def closed(self) -> bool:
        return self._closed

    def configuration_facts(self) -> dict:
        """Immutable non-secret configuration used to validate local recovery."""
        return {
            "allowed_origins": self._target_policy.allowed_origins,
            "authorization_acknowledged": self._target_policy.authorization_acknowledged,
            "limits": asdict(self._limits),
            "base_url": self._base_url,
            "credential_names": sorted(self._secrets),
            "assets": {
                key: asdict(value) for key, value in sorted(self._assets.items())
            },
            "custom_ca_sha256": sorted(
                hashlib.sha256(cert).hexdigest()
                for cert in self._ssl_context.get_ca_certs(binary_form=True)
            )
            if self._ssl_context is not None
            else None,
        }

    def capture_secret_literals(self) -> tuple[bytes, ...]:
        """Known literal and JSON-escaped credential forms for artifact redaction."""
        values = set()
        for secret in self._secrets.values():
            if secret:
                values.add(secret.encode("utf-8"))
                values.add(json.dumps(secret, ensure_ascii=True)[1:-1].encode("ascii"))
                values.add(json.dumps(secret, ensure_ascii=False)[1:-1].encode("utf-8"))
        return tuple(sorted(values))

    async def validate_steps(self, steps: tuple[RequestStep, ...]) -> None:
        """Offline target/credential preflight before any workflow is dispatched."""
        from aiperf.transport.render import resolve_text

        def check(value):
            if isinstance(value, str):
                for match in re.finditer(
                    r"\{\{secrets\.[A-Za-z_][A-Za-z0-9_]*\}\}", value
                ):
                    resolve_text(match.group(), self._secrets)
            elif isinstance(value, dict):
                for item in value.values():
                    check(item)
            elif isinstance(value, (tuple, list)):
                for item in value:
                    check(item)

        for step in steps:
            check(asdict(step))
            prepare_request(
                replace(step, body=RequestBody(BodyKind.NONE)),
                target_policy=self._target_policy,
                base_url=self._base_url,
                secrets=self._secrets,
            )

    async def close(self) -> None:
        self._closed = True
        if self._session is not None:
            await self._session.close()

    async def verify_assets(self) -> None:
        """Verify task assets off the event loop, once before the hot request path."""

        if self._closed:
            raise TransportError("TRANSPORT_CLOSED", "transport_is_closed")
        for asset_id, asset in self._assets.items():
            if asset_id not in self._verified_assets:
                assert self._asset_store is not None
                await asyncio.to_thread(self._asset_store.verify, asset)
                self._verified_assets.add(asset_id)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise TransportError("TRANSPORT_CLOSED", "transport_is_closed")
        if self._session is None:
            connector = aiohttp.TCPConnector(
                limit=self._limits.max_connections,
                ssl=self._ssl_context if self._ssl_context is not None else True,
            )
            session = aiohttp.ClientSession(
                connector=connector,
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=False,
                skip_auto_headers={"User-Agent"},
            )
            # aiohttp 3.13.5 retries stale persistent connections for idempotent
            # methods by default. Its public API has no switch for this policy.
            # Keep this guarded, version-pinned adaptation under a wire-level test.
            if not hasattr(session, "_retry_connection"):
                await session.close()
                raise TransportError(
                    "TRANSPORT_VERSION_ERROR", "single_attempt_control_unavailable"
                )
            session._retry_connection = False
            self._session = session
        return self._session

    async def send(
        self,
        step: RequestStep,
        *,
        response_sink: ChunkSink | None = None,
        chunk_observer: ChunkObserver | None = None,
        request_observer: Callable[[], None] | None = None,
    ) -> HttpResponseFacts:
        """Read to HTTP EOF, or fail explicitly; cache limits never stop the clock."""

        if self._closed:
            raise TransportError("TRANSPORT_CLOSED", "transport_is_closed")
        if response_sink is not None and not callable(response_sink):
            raise TypeError("response_sink must be an async callable")
        if chunk_observer is not None and not callable(chunk_observer):
            raise TypeError("chunk_observer must be an async callable")
        prepared = prepare_request(
            step,
            target_policy=self._target_policy,
            base_url=self._base_url,
            secrets=self._secrets,
        )
        # Reject every unresolved/unlisted reference before opening any file or
        # sending any request. Only this Run's allowlisted assets are readable.
        for part in prepared.parts:
            if part.is_file and part.value not in self._assets:
                raise TransportError(
                    "REQUEST_BUILD_ERROR", "asset_not_in_task_allowlist"
                )
        if any(part.is_file for part in prepared.parts):
            await self.verify_assets()

        total = self._limits.total_timeout_seconds
        if step.timeout_seconds is not None:
            total = min(total, step.timeout_seconds)
        timeout = aiohttp.ClientTimeout(
            total=total,
            connect=min(total, self._limits.connect_timeout_seconds),
            sock_connect=min(total, self._limits.connect_timeout_seconds),
            ceil_threshold=float("inf"),
        )
        started: float | None = None
        response_status: int | None = None
        received = 0
        response_complete = False

        def failed(error: AIperfError) -> AIperfError:
            details = dict(error.details or {})
            details.update(
                http_status=response_status,
                received_bytes=received,
                response_complete=response_complete,
            )
            if started is not None:
                details["elapsed_ms"] = (perf_counter() - started) * 1000
            error.details = details
            return error

        try:
            with ExitStack() as handles:
                data: object = prepared.data
                if prepared.parts:
                    writer = aiohttp.MultipartWriter("form-data")
                    for part in prepared.parts:
                        if part.is_file:
                            assert self._asset_store is not None
                            source = handles.enter_context(
                                self._asset_store.open(
                                    self._assets[part.value], verify_integrity=False
                                )
                            )
                            payload = writer.append(
                                source, {"Content-Type": "application/octet-stream"}
                            )
                            payload.set_content_disposition(
                                "form-data", name=part.name, filename=part.filename
                            )
                        else:
                            payload = writer.append(part.value)
                            payload.set_content_disposition("form-data", name=part.name)
                    data = writer
                session = await self._get_session()
                started = perf_counter()
                # Also bound asynchronous sink work; ClientTimeout alone only
                # covers aiohttp's I/O, not time spent awaiting the caller's sink.
                async with asyncio.timeout(total):
                    if request_observer is not None:
                        request_observer()
                    async with session.request(
                        prepared.method,
                        prepared.url,
                        headers=prepared.headers,
                        data=data,
                        timeout=timeout,
                        allow_redirects=False,
                        raise_for_status=False,
                    ) as response:
                        response_status = response.status
                        headers_ms = (perf_counter() - started) * 1000
                        cached = bytearray()
                        received = 0
                        first_byte_ms = None
                        async for chunk in response.content.iter_chunked(_READ_CHUNK):
                            if not chunk:
                                continue
                            if first_byte_ms is None:
                                first_byte_ms = (perf_counter() - started) * 1000
                            received += len(chunk)
                            if received > self._limits.max_response_bytes:
                                raise TransportError(
                                    "RESPONSE_TOO_LARGE",
                                    "complete_response_limit_exceeded",
                                )
                            cache_left = self._limits.max_response_cache_bytes - len(
                                cached
                            )
                            if cache_left > 0:
                                cached.extend(chunk[:cache_left])
                            if chunk_observer is not None:
                                try:
                                    await chunk_observer(
                                        bytes(chunk), (perf_counter() - started) * 1000
                                    )
                                except asyncio.CancelledError:
                                    raise
                                except Exception:
                                    raise TransportError(
                                        "STREAM_OBSERVER_ERROR",
                                        "stream_observer_failed",
                                    ) from None
                            if response_sink is not None:
                                try:
                                    await response_sink(chunk)
                                except asyncio.CancelledError:
                                    raise
                                except AIperfError:
                                    raise
                                except Exception:
                                    raise TransportError(
                                        "CAPTURE_WRITE_ERROR", "response_sink_failed"
                                    ) from None
                        response_complete = True
                        facts = HttpResponseFacts(
                            http_status=response.status,
                            headers=tuple(
                                (
                                    name.decode("ascii", "surrogateescape"),
                                    value.decode("utf-8", "surrogateescape"),
                                )
                                for name, value in response.raw_headers
                            ),
                            body=bytes(cached),
                            received_bytes=received,
                            body_truncated=received > len(cached),
                            response_complete=True,
                            elapsed_ms=(perf_counter() - started) * 1000,
                            response_headers_ms=headers_ms,
                            first_body_byte_ms=first_byte_ms,
                        )
                        return facts
        except asyncio.CancelledError:
            raise
        except AIperfError as error:
            failed(error)
            raise
        except aiohttp.ConnectionTimeoutError:
            raise failed(
                TransportError("CONNECT_TIMEOUT", "connection_deadline_exceeded")
            ) from None
        except (asyncio.TimeoutError, aiohttp.ServerTimeoutError):
            raise failed(
                TransportError("REQUEST_TIMEOUT", "request_deadline_exceeded")
            ) from None
        except (
            aiohttp.ClientConnectorCertificateError,
            aiohttp.ClientConnectorSSLError,
            ssl.SSLError,
        ):
            raise failed(
                TransportError("TLS_ERROR", "tls_verification_or_handshake_failed")
            ) from None
        except aiohttp.ClientConnectorDNSError:
            raise failed(TransportError("DNS_ERROR", "dns_lookup_failed")) from None
        except aiohttp.ClientConnectorError as error:
            code = (
                "DNS_ERROR"
                if isinstance(error.os_error, socket.gaierror)
                else "CONNECT_ERROR"
            )
            raise failed(
                TransportError(code, "connection_could_not_be_established")
            ) from None
        except (
            aiohttp.ServerDisconnectedError,
            aiohttp.ClientPayloadError,
            aiohttp.ClientConnectionError,
        ):
            raise failed(
                TransportError("CONNECTION_RESET", "connection_or_response_incomplete")
            ) from None
        except (aiohttp.InvalidURL, ValueError, UnicodeError):
            raise failed(
                TransportError("REQUEST_BUILD_ERROR", "invalid_request_encoding")
            ) from None
        except aiohttp.ClientError:
            raise failed(
                TransportError("CONNECT_ERROR", "http_client_failure")
            ) from None
        except Exception:
            raise failed(
                TransportError("ENGINE_INTERNAL_ERROR", "unexpected_transport_failure")
            ) from None

    async def send_json(self, step: RequestStep) -> object:
        """Convenience for explicit JSON consumers; does not classify HTTP status."""

        return (await self.send(step)).json_body()
