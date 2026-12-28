"""I5: Simulated or failed provider calls fail closed (503/exception), unless offline/simulated explicitly requested."""

from __future__ import annotations

import os
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient


@pytest.mark.asyncio
async def test_chaineye_explorer_fails_closed_without_allow_simulated():
    """I5: fetch_address_transactions raises ProviderUnavailable when providers fail/unconfigured."""
    from services.chaineye.graph.explorer import ProviderUnavailable, fetch_address_transactions

    with patch.dict(
        os.environ,
        {"ALCHEMY_API_KEY": "", "ETHERSCAN_API_KEY": ""},
    ):
        with pytest.raises(ProviderUnavailable):
            await fetch_address_transactions(
                "0x71C83638379185a61142b19127765F14f0D6498B",
                chain="ethereum",
                allow_simulated=False,
            )

        # Explicit allow_simulated=True succeeds
        txs = await fetch_address_transactions(
            "0x71C83638379185a61142b19127765F14f0D6498B",
            chain="ethereum",
            allow_simulated=True,
        )
        assert len(txs) > 0


def test_chaineye_trace_wallet_fails_closed_http_503():
    """I5: POST /trace/wallet returns HTTP 503 when upstream chain provider is unavailable."""
    from services.chaineye.main import app
    from shared.auth import Role, create_access_token

    tok = create_access_token(str(uuid4()), Role.INVESTIGATOR.value, "inv@test.local")
    with patch.dict(os.environ, {"ALCHEMY_API_KEY": "", "ETHERSCAN_API_KEY": ""}):
        with TestClient(app) as client:
            r = client.post(
                "/trace/wallet",
                json={"wallet_address": "0x71C83638379185a61142b19127765F14f0D6498B", "chain": "ethereum"},
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert r.status_code == 503

