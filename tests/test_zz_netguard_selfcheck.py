"""The conftest network guard refuses non-loopback connects and DNS, allows loopback."""
import socket

import pytest

pytestmark = pytest.mark.allow_blocked_network


def test_external_connect_is_refused():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(OSError, match="tests are offline"):
            s.connect(("192.0.2.1", 443))  # TEST-NET-1, never routable
    finally:
        s.close()


def test_external_dns_is_refused():
    with pytest.raises(OSError, match="tests are offline"):
        socket.getaddrinfo("example.com", 443)


def test_loopback_is_allowed():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    c = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        c.connect(srv.getsockname())
    finally:
        c.close()
        srv.close()



def test_a_swallowed_attempt_is_still_recorded_for_teardown():
    """Code that catches the OSError cannot hide the attempt: _no_external_network fails the
    test at teardown from this record (this test opts out of that with its marker)."""
    from tests import conftest

    try:
        socket.getaddrinfo("example.com", 443)
    except OSError:
        pass
    assert any("example.com" in a for a in conftest._BLOCKED_ATTEMPTS)
