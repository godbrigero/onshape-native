"""Failed browser calls retain a bounded explanation without replaying writes."""
import asyncio
import httpx
import pytest
import onshape_native.client as module

@pytest.mark.parametrize("status", [400, 429])
def test_failed_call_retains_bounded_server_evidence(monkeypatch, status):
    monkeypatch.setattr(module, "load_config", lambda: {"port": 8766, "token": "synthetic-test-token"})
    calls = []
    def reject(request):
        calls.append(request)
        return httpx.Response(200, json={"status": status,
            "body": {"message": "Synthetic invalid field", "context": "x" * 2000},
            "response_headers": {"retry-after": "120", "x-ratelimit-remaining": "0"}})
    async def check():
        client = module.Client(transport=httpx.MockTransport(reject))
        try:
            with pytest.raises(module.OnshapeError) as error:
                await client.request("POST", "/api/v9/documents", body={"synthetic": True})
            assert error.value.status == status
            assert "Synthetic invalid field" in str(error.value)
            assert "Inspect state" in str(error.value) or "do not guess" in str(error.value)
            assert len(error.value.response_excerpt) == 600
            assert len(calls) == 1
            if status == 429:
                assert error.value.rate_limit["retry_after_seconds"] == 120
        finally:
            await client.close()
    asyncio.run(check())
