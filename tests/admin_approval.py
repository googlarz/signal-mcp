"""For tests of what an account-control tool does once it may run: opted in and approved."""
import pytest

import signal_mcp.server as server


@pytest.fixture
def admin_approved(monkeypatch):
    real = server._confirm_send

    async def approve(ctx, name, *args, **kwargs):
        return None if name in server._ADMIN_TOOLS else await real(ctx, name, *args, **kwargs)

    monkeypatch.setattr(server, "_ADMIN_TOOLS_ENABLED", True)
    monkeypatch.setattr(server, "_confirm_send", approve)
