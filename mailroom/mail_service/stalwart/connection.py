import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests

from mailroom.mail_service.stalwart.dialect import Dialect
from mailroom.mail_service.stalwart.errors import (
    StalwartError,
    StalwartUnauthorizedError,
    StalwartUnavailableError,
)

# Gateway statuses a load balancer returns when the JMAP server behind it is down or overloaded.
UNAVAILABLE_STATUS_CODES = (502, 503, 504)
# What breaks a stream of events once it is open, besides the failures of any request.
STREAM_ERRORS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
    requests.exceptions.ChunkedEncodingError,
)


@dataclass
class ConnectionInfo:
    """Where to reach a Stalwart server and how to authenticate.

    Either ``token`` (an API key secret, sent as a Bearer token) or ``username``/``password``
    (HTTP Basic; also used for master-user logins of the form ``account%admin``).

    ``pin_origin`` sends API calls to ``url`` whatever the session document names: a server
    Mailroom did not deploy hands out its own public URL, which may not be where Mailroom reaches it.
    ``dialect`` names the properties the way the server's release does.
    """

    url: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)  # never in a traceback's locals
    token: str | None = field(default=None, repr=False)
    timeout: tuple[float, float] = (15.0, 60.0)
    verify_ssl: bool = True
    pin_origin: bool = False
    dialect: Dialect = field(default_factory=Dialect.pinned)


class SessionStore:
    """Persists a discovered JMAP session document (in Redis, for instance)."""

    def __init__(
        self, get: Callable[[], dict | None], set: Callable[[dict], None], clear: Callable[[], None]
    ) -> None:
        self.get = get
        self.set = set
        self.clear = clear


def http_session_factory() -> requests.Session:
    """Builds the HTTP session; tests swap this to mount a fake server."""

    return requests.Session()


class JMAPConnection:
    """An authenticated connection to one Stalwart server plus its discovered JMAP session."""

    def __init__(self, info: ConnectionInfo, session_store: SessionStore | None = None) -> None:
        self.info = info
        self._store = session_store
        self._http = http_session_factory()
        self._http.verify = info.verify_ssl
        if info.token:
            self._http.headers["Authorization"] = f"Bearer {info.token}"
        elif info.username is not None:
            self._http.auth = (info.username, info.password or "")

        self.session: dict = {}
        self._load_session()

    # --- session ----------------------------------------------------------

    def _load_session(self) -> None:
        if self._store and (session := self._store.get()):
            self.session = session
            return

        self.discover()

    def discover(self) -> None:
        """Fetches the JMAP session document from ``/.well-known/jmap``."""

        self.session = self.request("GET", urljoin(self.info.url, "/.well-known/jmap"))
        self.session["timestamp"] = time.time()
        if self._store:
            self._store.set(self.session)

    def forget_session(self) -> None:
        if self._store:
            self._store.clear()

    @property
    def dialect(self) -> Dialect:
        return self.info.dialect

    @property
    def capabilities(self) -> dict:
        return self.session.get("capabilities") or {}

    @property
    def api_url(self) -> str:
        api_url = self.session["apiUrl"]
        if not self.info.pin_origin:
            return api_url
        path = urlsplit(api_url)
        return urljoin(self.info.url, path.path + (f"?{path.query}" if path.query else ""))

    @property
    def primary_accounts(self) -> dict:
        return self.session.get("primaryAccounts") or {}

    @property
    def accounts(self) -> dict:
        return self.session.get("accounts") or {}

    @property
    def state(self) -> str | None:
        return self.session.get("state")

    # --- transport --------------------------------------------------------

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict | None = None,
        json: Any = None,
        params: dict | None = None,
        timeout: tuple[float, float] | None = None,
        return_json: bool = True,
    ) -> Any:
        """Sends one HTTP request, translating failures into StalwartError subclasses."""

        try:
            response = self._http.request(
                method,
                url,
                headers=headers,
                json=json,
                params=params,
                timeout=timeout or self.info.timeout,
            )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            raise StalwartUnavailableError(f"{method} {url}: {e}") from e

        raise_for_status(response)
        return response.json() if return_json else response.content

    def get_events(
        self, url: str, params: dict | None = None, deadline: float | None = None
    ) -> Iterator[Any]:
        """The JSON data of each server-sent event at ``url``, until the stream ends or ``deadline``
        (a ``time.monotonic`` value) passes. Closing the stream early stops the server's work."""

        try:
            with self._http.get(url, params=params, stream=True, timeout=self.info.timeout) as response:
                raise_for_status(response)
                response.encoding = "utf-8"
                for line in response.iter_lines(decode_unicode=True):
                    if not line.startswith("data:"):
                        continue
                    yield json.loads(line.removeprefix("data:"))
                    if deadline is not None and time.monotonic() > deadline:
                        return
        except STREAM_ERRORS as e:
            raise StalwartUnavailableError(f"GET {url}: {e}") from e


def raise_for_status(response: requests.Response) -> None:
    if response.ok:
        return

    detail = f"HTTP {response.status_code} from {response.url}: {response.text[:500]}"
    if response.status_code in UNAVAILABLE_STATUS_CODES:
        raise StalwartUnavailableError(detail)
    if response.status_code in (401, 403):
        raise StalwartUnauthorizedError(detail)
    raise StalwartError(detail)
