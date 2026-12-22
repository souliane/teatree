import errno
import itertools
import logging
import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from unittest.mock import patch

import httpcore
import httpx
import pytest

from teatree.backends.gitlab import http_client
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.ci import GitLabCIService
from teatree.backends.gitlab.http_client import GitLabHTTPClient
from teatree.backends.http_retry import SimpleRetryTransport
from teatree.forge_client import gitlab_client
from teatree.forge_client.pool import api
from teatree.forge_client.pool.admission import ConnectAdmission
from teatree.forge_client.pool.backend import AdmittedBackend
from teatree.forge_client.pool.pool import ForgePool, retrying_connects
from teatree.forge_client.pool.stats import ConnectStats
from teatree.forge_writer.policy import admit
from teatree.forge_writer.transport import PinnedSender
from teatree.ops.models import GitLabProject
from teatree.utils.exception_chain import exception_chain
from tests._declared_repos import declaring, entry
from tests._forge_pool_kit import IPV4, IPV6, FakeClock, StubBackend, resolve_both_families

FAKE_TOKEN = "test-token"

URL = "https://forge.test/api/v4/projects/1"
PRIVATE = ["10.0.0.1"]


def resolve_one(host: str, port: int) -> list[tuple]:
    return [(2, 1, 6, "", (PRIVATE[0], port))]


def build_pool(backend: StubBackend, clock: FakeClock | None = None, **kwargs: object) -> ForgePool:
    clock = clock or FakeClock()
    return ForgePool(inner=backend, resolve=resolve_one, clock=clock, sleep=clock.sleep, **kwargs)


@pytest.fixture(autouse=True)
def no_ambient_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slot sets the proxy variables; the pool tests judge the direct path unless a test sets them."""
    for name in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch) -> StubBackend:
    backend = StubBackend()
    monkeypatch.setattr(ForgePool, "_shared", build_pool(backend))
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", lambda _, *a, **k: backend.connect_tcp(*a, **k))
    return backend


class TestOneConnectionPerProcess:
    def test_two_core_reads_share_one_connection_only_with_the_pooled_binding(
        self, monkeypatch: pytest.MonkeyPatch, shared: StubBackend
    ) -> None:
        core = GitLabHTTPClient(token=FAKE_TOKEN, base_url="https://forge.test/api/v4")
        core.get_json("projects/1")
        core.get_json("projects/2")
        assert shared.connects == [PRIVATE[0]]
        pooled_requests = shared.request_lines.copy()
        shared.connects.clear()
        shared.request_lines.clear()

        monkeypatch.setattr(http_client, "client_for_url", lambda _url: httpx)
        core.get_json("projects/1")
        core.get_json("projects/2")

        assert len(shared.connects) == 2
        assert shared.request_lines == pooled_requests

    @pytest.mark.parametrize("send", [api.patch, api.head, api.options], ids=["patch", "head", "options"])
    def test_every_request_verb_of_the_facade_reuses_the_shared_connection(
        self, shared: StubBackend, send: Callable[..., httpx.Response]
    ) -> None:
        api.get(URL)

        send(URL)

        assert shared.connects == [PRIVATE[0]]
        assert shared.request_lines[-1].startswith(send.__name__.upper().encode())

    def test_a_streamed_read_reuses_the_shared_connection(self, shared: StubBackend) -> None:
        api.get(URL)

        with api.stream("GET", URL) as response:
            response.read()

        assert shared.connects == [PRIVATE[0]]
        assert len(shared.request_lines) == 2

    def test_the_facade_passes_every_other_httpx_name_through(self) -> None:
        assert api.HTTPError is httpx.HTTPError
        assert api.Response is httpx.Response


class TestTheJobTraceRead:
    def test_it_rides_the_shared_connection_like_every_other_read(self, shared: StubBackend) -> None:
        shared.responses = {
            b"/projects/group%2Fproject ": b'{"id": 5, "path_with_namespace": "group/project", "path": "project"}',
            b"/pipelines?": b'[{"id": 7, "ref": "main", "status": "failed"}]',
            b"/pipelines/7/jobs": b'[{"id": 2, "name": "lint", "status": "failed"}]',
            b"/jobs/2/trace": b"collected 1 item\nAssertionError: boom\n",
        }
        service = GitLabCIService(GitLabAPI(token=FAKE_TOKEN, base_url="https://forge.test/api/v4"))

        read = service.fetch_pipeline_errors(project="group/project", ref="main")

        assert "AssertionError: boom" in read.findings[0]
        assert shared.connects == [PRIVATE[0]]


class TestConnectAdmission:
    def test_ten_concurrent_reads_never_connect_more_than_two_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        backend = StubBackend(connect_seconds=0.05)
        real_connect = backend.connect_tcp
        first_two_meet = threading.Barrier(2, timeout=10)
        arrivals = itertools.count()

        def connect_once_a_partner_arrives(
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: object = None,
        ) -> object:
            if next(arrivals) < 2:
                first_two_meet.wait()
            return real_connect(host, port, timeout, local_address, socket_options)

        monkeypatch.setattr(backend, "connect_tcp", connect_once_a_partner_arrives)
        pool = ForgePool(inner=backend, resolve=resolve_one)

        with ThreadPoolExecutor(max_workers=10) as threads:
            statuses = list(threads.map(lambda _: pool.client.get(URL).status_code, range(10)))

        assert statuses == [200] * 10
        assert backend.peak == 2

    def test_a_connect_exactly_one_minute_after_the_first_needs_no_wait(self) -> None:
        backend = StubBackend(keep_alive=False)
        clock = FakeClock()
        pool = build_pool(backend, clock)
        for _ in range(12):
            pool.client.get(URL)
        clock.now += 60.0

        pool.client.get(URL)

        assert clock.now == pytest.approx(60.0)

    def test_a_connect_thirty_seconds_after_the_first_still_waits_for_the_minute(self) -> None:
        backend = StubBackend(keep_alive=False)
        clock = FakeClock()
        pool = build_pool(backend, clock)
        for _ in range(12):
            pool.client.get(URL)
        clock.now += 30.0

        with pytest.raises(httpx.ConnectTimeout, match=r"forge.test:443"):
            pool.client.get(URL, timeout=httpx.Timeout(5.0, connect=2.0))

        assert len(backend.connects) == 12


class TestTheConnectionCap:
    def test_a_fifth_open_response_waits_for_one_of_four_connections_to_free_up(self) -> None:
        pool = build_pool(StubBackend())
        with ExitStack() as held:
            for _ in range(4):
                held.enter_context(pool.client.stream("GET", URL))

            with pytest.raises(httpx.PoolTimeout):
                pool.client.get(URL, timeout=httpx.Timeout(5.0, pool=0.1))


class TestPoolDefaults:
    def test_httpcore_receives_a_thirty_second_idle_expiry(self) -> None:
        with (
            patch("httpcore.ConnectionPool", wraps=httpcore.ConnectionPool) as construct,
            build_pool(StubBackend()).client as client,
        ):
            assert client.get(URL).status_code == 200

        assert construct.call_args.kwargs["keepalive_expiry"] == pytest.approx(30.0)

    def test_requests_default_to_fifteen_seconds_with_five_to_connect(self) -> None:
        with build_pool(StubBackend()).client as client:
            response = client.get(URL)

        assert response.request.extensions["timeout"] == {"connect": 5.0, "read": 15.0, "write": 15.0, "pool": 15.0}

    def test_an_unbounded_request_still_gives_connect_admission_five_seconds(self) -> None:
        backend = StubBackend()
        with build_pool(backend).client as client:
            assert client.get(URL, timeout=None).status_code == 200

        assert backend.timeouts == [5.0]

    def test_admission_polls_every_fifty_milliseconds_up_to_the_deadline(self) -> None:
        clock = FakeClock()
        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.sleep(seconds)

        with ForgePool(
            inner=StubBackend(keep_alive=False), resolve=resolve_one, clock=clock, sleep=sleep
        ).client as client:
            for _ in range(12):
                client.get(URL)

            with pytest.raises(httpx.ConnectTimeout):
                client.get(URL, timeout=httpx.Timeout(15.0, connect=0.11))

        assert sleeps == pytest.approx([0.05, 0.05, 0.01])


class TestNamedConnectFailures:
    def test_the_error_names_the_host_and_the_family_and_error_of_each_address(self) -> None:
        backend = StubBackend(
            failures={
                IPV6: httpcore.ConnectError("[Errno 101] Network is unreachable"),
                IPV4: httpcore.ConnectError("[Errno 111] Connection refused"),
            }
        )
        pool = ForgePool(inner=backend, resolve=resolve_both_families)

        with pytest.raises(httpx.ConnectError) as caught:
            pool.client.get(URL)

        text = str(caught.value)
        assert "forge.test:443" in text
        assert f"IPv6 {IPV6}: [Errno 101] Network is unreachable" in text
        assert f"IPv4 {IPV4}: [Errno 111] Connection refused" in text

    def test_the_os_error_behind_the_last_failed_address_stays_in_the_cause_chain(self) -> None:
        unreachable = httpcore.ConnectError("[Errno 101] Network is unreachable")
        unreachable.__cause__ = OSError(errno.ENETUNREACH, "unreachable")
        refused = httpcore.ConnectError("[Errno 111] Connection refused")
        refused.__cause__ = ConnectionRefusedError(errno.ECONNREFUSED, "refused")
        pool = ForgePool(inner=StubBackend(failures={IPV6: unreachable, IPV4: refused}), resolve=resolve_both_families)

        with pytest.raises(httpx.ConnectError) as caught:
            pool.client.get(URL)

        assert [link.errno for link in exception_chain(caught.value) if isinstance(link, OSError)] == [
            errno.ECONNREFUSED
        ]

    def test_a_refused_slot_keeps_what_the_earlier_addresses_said(self) -> None:
        clock = FakeClock()
        backend = AdmittedBackend(
            StubBackend(failures={IPV6: httpcore.ConnectError("[Errno 101] Network is unreachable")}),
            ConnectAdmission(clock=clock, sleep=clock.sleep, per_minute=1),
            ConnectStats(clock=clock),
            resolve=resolve_both_families,
            clock=clock,
        )

        with pytest.raises(httpcore.ConnectTimeout) as caught:
            backend.connect_tcp("forge.test", 443, 1.0)

        text = str(caught.value)
        assert f"forge.test:443: IPv6 {IPV6}: [Errno 101] Network is unreachable; no connect slot free" in text
        assert text.count("forge.test:443") == 1

    def test_every_address_timing_out_is_a_connect_timeout(self) -> None:
        backend = StubBackend(failures={IPV4: httpcore.ConnectTimeout("timed out"), IPV6: httpcore.ConnectTimeout("t")})
        pool = ForgePool(inner=backend, resolve=resolve_both_families)

        with pytest.raises(httpx.ConnectTimeout, match="IPv4"):
            pool.client.get(URL)

    def test_a_failed_name_lookup_says_so(self) -> None:
        def fail(host: str, port: int) -> list[tuple]:
            raise OSError(-2, "Name or service not known")

        pool = ForgePool(inner=StubBackend(), resolve=fail)

        with pytest.raises(httpx.ConnectError, match=r"forge.test:443.*DNS"):
            pool.client.get(URL)


class TestTheHourlyLine:
    def test_connect_p95_keeps_the_latest_thousand_samples(self, caplog: pytest.LogCaptureFixture) -> None:
        clock = FakeClock()
        stats = ConnectStats(clock=clock)
        caplog.set_level(logging.INFO, logger="teatree.forge_client.pool")
        stats.connected(1.0)
        for _ in range(950):
            stats.connected(0.0)
        for _ in range(50):
            stats.connected(1.0)
        clock.now = 3600

        stats.log_if_due()

        (line,) = [record.getMessage() for record in caplog.records]
        assert "new_connects=1001" in line
        assert line.endswith("connect_p95_ms=0")

    @pytest.mark.parametrize(("samples", "p95_ms"), [(20, 190), (21, 200)])
    def test_connect_p95_uses_the_nearest_rank(
        self, caplog: pytest.LogCaptureFixture, samples: int, p95_ms: int
    ) -> None:
        clock = FakeClock()
        stats = ConnectStats(clock=clock)
        caplog.set_level(logging.INFO, logger="teatree.forge_client.pool")
        for duration_ms in range(samples * 10, 0, -10):
            stats.connected(duration_ms / 1000)
        clock.now = 3600

        stats.log_if_due()

        (line,) = [record.getMessage() for record in caplog.records]
        assert line.endswith(f"connect_p95_ms={p95_ms}")

    def test_one_line_follows_the_first_request_after_an_hour_and_none_before(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        clock = FakeClock()
        backend = StubBackend(clock=clock, clock_seconds_per_connect=0.04)
        pool = build_pool(backend, clock)
        caplog.set_level(logging.INFO, logger="teatree.forge_client.pool")
        for _ in range(3):
            pool.client.get(URL)
        clock.now = 3599
        pool.client.get(URL)
        assert caplog.records == []

        clock.now = 3600
        pool.client.get(URL)
        pool.client.get(URL)

        (line,) = [record.getMessage() for record in caplog.records]
        assert f"pid={os.getpid()} requests=5 new_connects=1 reused=4 failed_connects=0 connect_p95_ms=40" in line

    def test_a_failed_connect_is_counted(self, caplog: pytest.LogCaptureFixture) -> None:
        clock = FakeClock()
        pool = ForgePool(
            inner=StubBackend(failures={PRIVATE[0]: httpcore.ConnectError("refused")}),
            resolve=resolve_one,
            clock=clock,
            sleep=clock.sleep,
        )
        caplog.set_level(logging.INFO, logger="teatree.forge_client.pool")
        with pytest.raises(httpx.ConnectError):
            pool.client.get(URL)
        clock.now = 3600

        with pytest.raises(httpx.ConnectError):
            pool.client.get(URL)

        assert "requests=2 new_connects=0 reused=0 failed_connects=2" in caplog.records[0].getMessage()


class TestAStaleKeepAliveConnection:
    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_a_read_is_sent_again_on_a_fresh_connection(self, method: str) -> None:
        backend = StubBackend(drop_reused=True)
        pool = build_pool(backend)
        pool.client.get(URL)

        assert pool.client.request(method, URL).status_code == 200
        assert len(backend.connects) == 2

    def test_a_post_is_never_sent_twice(self) -> None:
        backend = StubBackend(drop_reused=True)
        pool = build_pool(backend)
        pool.client.get(URL)

        with pytest.raises(httpx.RemoteProtocolError):
            pool.client.post(URL, json={})

        assert [line.split()[0] for line in backend.request_lines] == [b"GET", b"POST"]


class TestTheSharedPool:
    def test_it_is_built_once_per_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ForgePool, "_shared", None)

        assert ForgePool.shared() is ForgePool.shared()

    def test_a_forked_child_gets_its_own_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ForgePool, "_shared", None)
        parent = ForgePool.shared()

        monkeypatch.setattr("teatree.forge_client.pool.pool.os.getpid", lambda: parent.pid + 1)

        assert ForgePool.shared() is not parent


class FixedToken:
    def token_for(self, _project_ref: str) -> str:
        return "write-token"

    def path_for(self, _project_ref: str) -> str:
        return "group/project"

    def refresh_soon(self) -> None:
        pass


class TestOverlayCallersShareThePool:
    @pytest.fixture(autouse=True)
    def forge_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gitlab_client, "GITLAB_API", "https://forge.test/api/v4")

    def test_the_rest_helpers_read_over_one_connection_when_no_client_is_injected(self, shared: StubBackend) -> None:
        gitlab_client.gitlab_get("/projects/1", client=None, token=FAKE_TOKEN)
        gitlab_client.gitlab_get_list("/projects/1/merge_requests", client=None, token=FAKE_TOKEN)

        assert shared.connects == [PRIVATE[0]]

    def test_an_injected_client_is_used_instead_and_left_open(self, shared: StubBackend) -> None:
        injected = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"id": 1})))

        assert gitlab_client.gitlab_get("/projects/1", client=injected, token=FAKE_TOKEN) == {"id": 1}

        assert shared.connects == []
        assert not injected.is_closed

    @pytest.fixture
    def waits(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        waited: list[float] = []
        monkeypatch.setattr(
            "teatree.forge_client.pool.pool.SimpleRetryTransport",
            partial(SimpleRetryTransport, max_retries=3, backoff_base=0.5, sleep=waited.append),
        )
        return waited

    def test_a_refused_connect_is_retried_until_one_succeeds(self, shared: StubBackend, waits: list[float]) -> None:
        shared.fail_first = 2

        assert gitlab_client.gitlab_get("/projects/1", client=None, token=FAKE_TOKEN) == []
        assert len(shared.connects) == 3
        assert waits == [0.5, 1.0]

    def test_connect_retries_are_bounded(self, shared: StubBackend, waits: list[float]) -> None:
        shared.fail_first = 99

        with pytest.raises(httpx.ConnectError):
            gitlab_client.gitlab_get("/projects/1", client=None, token=FAKE_TOKEN)

        assert len(shared.connects) == 4
        assert waits == [0.5, 1.0, 2.0]

    def test_a_reply_that_is_not_a_connect_failure_is_not_retried(self) -> None:
        sent: list[int] = []

        def attempt() -> httpx.Response:
            sent.append(1)
            msg = "slow"
            raise httpx.ReadTimeout(msg)

        with pytest.raises(httpx.ReadTimeout):
            retrying_connects(attempt)

        assert sent == [1]

    def test_the_forge_writer_sends_over_the_same_connection(self, shared: StubBackend) -> None:
        sender = PinnedSender(api="https://forge.test/api/v4", tokens=FixedToken())
        endpoint = "projects/1/merge_requests/2/notes"
        admitted = admit("POST", endpoint)

        assert sender.send(admitted, "POST", endpoint, {"body": "a"}).status_code == 200
        assert sender.send(admitted, "POST", endpoint, {"body": "b"}).status_code == 200

        assert shared.connects == [PRIVATE[0]]


class TestPhysicalConnectBudget:
    def test_each_resolved_address_spends_a_slot(self) -> None:
        clock = FakeClock()
        backend = StubBackend(failures={f"203.0.113.{i}": httpcore.ConnectError("refused") for i in range(1, 14)})
        pool = ForgePool(
            inner=backend,
            clock=clock,
            sleep=clock.sleep,
            resolve=lambda h, p: [(2, 1, 6, "", (ip, p)) for ip in backend.failures],
        )
        with pytest.raises(httpx.ConnectTimeout):
            pool.client.get(URL, timeout=1.0)
        assert len(backend.connects) == 12

    def test_address_fallback_spends_the_remaining_timeout(self) -> None:
        clock = FakeClock()
        backend = StubBackend(
            clock=clock, clock_seconds_per_connect=0.4, failures={IPV6: httpcore.ConnectError("refused")}
        )
        pool = ForgePool(inner=backend, clock=clock, sleep=clock.sleep, resolve=resolve_both_families)
        pool.client.get(URL, timeout=httpx.Timeout(5.0, connect=0.5))
        assert backend.timeouts[0] == pytest.approx(0.5)
        assert backend.timeouts[1] == pytest.approx(0.1)


def test_response_cookies_do_not_follow_the_next_projects_credential(shared: StubBackend) -> None:
    shared.response_headers = b"Set-Cookie: session=first; Path=/\r\n"
    first = GitLabHTTPClient(token=FAKE_TOKEN, base_url="https://forge.test/api/v4")
    second = GitLabHTTPClient(token=FAKE_TOKEN + "-other", base_url="https://forge.test/api/v4")
    first.get_json("projects/1")
    second.get_json("projects/2")
    assert b"Cookie:" not in shared.requests[1]
    assert b"private-token: " + (FAKE_TOKEN + "-other").encode() in shared.requests[1].lower()


class TestForgePool:
    @pytest.mark.django_db
    @pytest.mark.usefixtures("cold_config_store")
    def test_core_writes_share_the_pool_across_http_verbs(self, shared: StubBackend) -> None:
        GitLabProject.objects.learn(1, "group/proj")
        shared.responses = {b"/projects/1 ": b'{"id": 1, "path_with_namespace": "group/proj"}'}
        core = GitLabHTTPClient(token=FAKE_TOKEN, base_url="https://forge.test/api/v4")
        with declaring([entry("proj", "group/proj")]):
            statuses = [
                core.post_status("projects/1", {}),
                core.put_status("projects/1", {}),
                core.delete("projects/1"),
            ]
        assert statuses == [200] * 3
        assert len(shared.connects) == 1
        assert [line.split()[0] for line in shared.request_lines if not line.startswith(b"GET ")] == [
            b"POST",
            b"PUT",
            b"DELETE",
        ]


def test_default_dns_resolution_reaches_the_backend() -> None:
    backend = StubBackend()
    with (
        patch("teatree.forge_client.pool.backend.socket.getaddrinfo", return_value=resolve_one("forge.test", 443)),
        ForgePool(inner=backend).client as client,
    ):
        assert client.get(URL).status_code == 200
    assert backend.connects == [PRIVATE[0]]


@pytest.mark.parametrize("with_trace", [False, True])
def test_failed_address_fallback_does_not_hide_later_reused_requests(
    caplog: pytest.LogCaptureFixture, *, with_trace: bool
) -> None:
    clock = FakeClock()
    backend = StubBackend(failures={IPV6: httpcore.ConnectError("unreachable")})
    pool = ForgePool(inner=backend, resolve=resolve_both_families, clock=clock, sleep=clock.sleep)
    caplog.set_level(logging.INFO, logger="teatree.forge_client.pool")
    events: list[str] = []
    extensions = {"trace": lambda name, info: events.append(name)} if with_trace else {}
    for _ in range(3):
        pool.client.get(URL, extensions=extensions)
    clock.now = 3600
    pool.stats.log_if_due()
    assert "requests=3 new_connects=1 reused=2 failed_connects=1" in caplog.records[0].getMessage()
    if with_trace:
        assert "connection.connect_tcp.complete" in events


EGRESS_HOST = "egress.test"


def resolve_only_the_egress(host: str, port: int) -> list[tuple]:
    if host != EGRESS_HOST:
        msg = f"[Errno -3] no DNS for {host}"
        raise OSError(msg)
    return resolve_one(host, port)


class TestASlotReachesTheForgeThroughTheEgressProxy:
    """A slot has no DNS and no route of its own: only the proxy named in its environment resolves and connects."""

    @staticmethod
    def pool(backend: StubBackend, resolve: Callable[[str, int], list[tuple]]) -> ForgePool:
        clock = FakeClock()
        return ForgePool(inner=backend, resolve=resolve, clock=clock, sleep=clock.sleep)

    def test_an_https_read_tunnels_through_the_proxy_without_resolving_the_forge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        backend = StubBackend()

        response = self.pool(backend, resolve_only_the_egress).client.get(URL)

        assert response.status_code == 200
        assert backend.request_lines == [b"CONNECT forge.test:443 HTTP/1.1", b"GET /api/v4/projects/1 HTTP/1.1"]
        assert backend.connects == PRIVATE

    def test_the_lowercase_variable_is_honoured_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("https_proxy", f"http://{EGRESS_HOST}:3128")
        backend = StubBackend()

        self.pool(backend, resolve_only_the_egress).client.get(URL)

        assert backend.request_lines[0] == b"CONNECT forge.test:443 HTTP/1.1"

    def test_a_host_named_in_no_proxy_is_reached_directly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        monkeypatch.setenv("NO_PROXY", "db,forge.test")
        backend = StubBackend()

        self.pool(backend, resolve_one).client.get(URL)

        assert backend.request_lines == [b"GET /api/v4/projects/1 HTTP/1.1"]

    @pytest.mark.parametrize("entry", ["forge.test", ".forge.test", "*.forge.test"])
    def test_a_domain_entry_in_no_proxy_covers_its_subdomains_too(
        self, monkeypatch: pytest.MonkeyPatch, entry: str
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        monkeypatch.setenv("NO_PROXY", f"db,{entry}")
        backend = StubBackend()

        self.pool(backend, resolve_one).client.get("https://git.forge.test/api/v4/projects/1")

        assert backend.request_lines == [b"GET /api/v4/projects/1 HTTP/1.1"]

    def test_an_ipv6_entry_in_no_proxy_does_not_break_the_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        monkeypatch.setenv("NO_PROXY", "db,::1,127.0.0.1")
        backend = StubBackend()

        def resolve(host: str, port: int) -> list[tuple]:
            return resolve_one(host, port) if host == "::1" else resolve_only_the_egress(host, port)

        pool = self.pool(backend, resolve)
        pool.client.get(URL)
        pool.client.get("https://[::1]/health")

        assert backend.request_lines == [
            b"CONNECT forge.test:443 HTTP/1.1",
            b"GET /api/v4/projects/1 HTTP/1.1",
            b"GET /health HTTP/1.1",
        ]

    @pytest.mark.parametrize(
        ("entry", "url", "host"),
        [
            ("[::1]", "https://[::1]/health", "::1"),
            ("[::1]:8443", "https://[::1]:8443/health", "::1"),
            ("bücher.test", "https://bücher.test/health", "xn--bcher-kva.test"),
        ],
    )
    def test_a_valid_pattern_of_an_entry_survives_an_invalid_sibling(
        self, monkeypatch: pytest.MonkeyPatch, entry: str, url: str, host: str
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        monkeypatch.setenv("NO_PROXY", entry)
        backend = StubBackend()

        def resolve(name: str, port: int) -> list[tuple]:
            return resolve_one(name, port) if name == host else resolve_only_the_egress(name, port)

        self.pool(backend, resolve).client.get(url)

        assert backend.request_lines == [b"GET /health HTTP/1.1"]

    def test_a_malformed_no_proxy_entry_is_skipped_and_logged(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        monkeypatch.setenv("NO_PROXY", "a:b:c,db")
        backend = StubBackend()

        with caplog.at_level(logging.WARNING, logger="teatree.forge_client.pool.pool"):
            self.pool(backend, resolve_only_the_egress).client.get(URL)

        assert backend.request_lines[0] == b"CONNECT forge.test:443 HTTP/1.1"
        assert "'a:b:c'" in caplog.text

    def test_a_star_in_no_proxy_turns_the_proxy_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        monkeypatch.setenv("NO_PROXY", "*")
        backend = StubBackend()

        self.pool(backend, resolve_one).client.get(URL)

        assert backend.request_lines == [b"GET /api/v4/projects/1 HTTP/1.1"]

    def test_plain_http_stays_direct_so_the_forge_writer_is_not_sent_to_the_proxy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTPS_PROXY", f"http://{EGRESS_HOST}:3128")
        backend = StubBackend()

        self.pool(backend, resolve_one).client.get("http://writer.test/health")

        assert backend.request_lines == [b"GET /health HTTP/1.1"]

    def test_without_a_proxy_variable_nothing_changes(self) -> None:
        backend = StubBackend()

        self.pool(backend, resolve_one).client.get(URL)

        assert backend.request_lines == [b"GET /api/v4/projects/1 HTTP/1.1"]
