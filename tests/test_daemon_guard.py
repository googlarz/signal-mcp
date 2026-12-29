import socket

import pytest

from signal_mcp.config import DAEMON_PORT


def test_tests_cannot_reach_the_real_daemon():
    with socket.socket() as sock, pytest.raises(ConnectionRefusedError, match="real daemon"):
        sock.connect(("127.0.0.1", DAEMON_PORT))
