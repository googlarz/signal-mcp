import asyncio

from signal_mcp import server


class _Client:
    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    async def _ensure_caches(self):
        self.calls += 1
        if self.error:
            raise self.error


def test_prewarm_failure_warns_instead_of_raising(capsys):
    asyncio.run(server._prewarm_caches(_Client(TimeoutError("slow daemon"))))
    assert "could not pre-load names: TimeoutError: slow daemon" in capsys.readouterr().err


def test_prewarm_success_is_silent(capsys):
    client = _Client()
    asyncio.run(server._prewarm_caches(client))
    assert client.calls == 1
    assert capsys.readouterr().err == ""
