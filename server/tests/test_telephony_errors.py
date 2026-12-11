import asyncio

import httpx
import pytest

import telephony


def test_own_virtual_number_error_is_readable(monkeypatch):
    err = {"error": {"message": 'Parameter "contact" can not contain own virtual phone number',
                     "data": {"mnemonic": "own_virtual_phone_number_not_allowed"}}}
    monkeypatch.setattr(telephony, "TRANSPORT", httpx.MockTransport(lambda r: httpx.Response(200, json=err)))
    p = telephony.MegafonProvider(lambda *a: None, url="https://x", token="t", user="u", api="https://x", number="1")
    with pytest.raises(RuntimeError, match="номер самой АТС"):
        asyncio.run(p._rpc("https://x/v4.0", "start.employee_call"))
