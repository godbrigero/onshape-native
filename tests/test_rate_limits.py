import json

import httpx
import pytest

from onshape_native.client import Client, OnshapeError, rate_metadata


@pytest.mark.parametrize('retry,seconds', [('70550', 70550), (None, None), ('invalid', None)])
async def test_rate_limit_metadata_survives_tool_error(retry, seconds):
    calls = []
    def response(request):
        calls.append(request)
        return httpx.Response(200, json={'status':429, 'body':{}, 'response_headers':
            {'Retry-After':retry, 'X-RateLimit-Remaining':'0'} if retry else {}})
    client = Client(transport=httpx.MockTransport(response))
    try:
        with pytest.raises(OnshapeError) as caught:
            await client.request('GET', '/api/v17/partstudios/features')
        assert caught.value.status == 429
        assert caught.value.rate_limit['retry_after_seconds'] == seconds
        assert caught.value.rate_limit['reset_known'] == (seconds is not None)
        assert json.dumps(client.rate, separators=(',', ':')) in str(caught.value)
        assert len(calls) == 1
    finally:
        await client.close()


def test_retry_after_http_date_and_invalid_dates():
    assert rate_metadata({'retry-after':'Wed, 21 Oct 2015 07:28:00 GMT'})['retry_after_seconds'] == 0
    assert rate_metadata({'retry-after':'Wed, 21 Oct 2015 07:28:00'})['reset_known'] is False
