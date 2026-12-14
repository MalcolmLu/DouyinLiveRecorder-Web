import json
import unittest
from unittest.mock import AsyncMock, patch

from src import spider


class DouyuPlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def test_playback_uses_requested_quality_and_same_device(self):
        challenge = dict(enc_time=2, is_special=0, rand_str='sample', key='test', enc_data='fixture')
        media = dict(rtmp_url='https://example.org', rtmp_live='live.flv')
        request = AsyncMock(side_effect=[json.dumps(dict(data=challenge)), json.dumps(dict(data=media))])
        with patch.object(spider, 'async_req', request):
            reply = await spider.get_douyu_stream_data('123', '3', proxy_addr='http://localhost:9000')
        first, second = [call.kwargs for call in request.await_args_list]
        self.assertEqual(reply['data'], media)
        self.assertTrue(first['url'].endswith('?did=' + second['data']['did']))
        self.assertTrue(second['url'].endswith('/getH5PlayV1/123'))
        self.assertEqual(second['data']['rate'], '3')
        self.assertEqual(second['proxy_addr'], first['proxy_addr'])
        self.assertTrue(first['verify'] and second['verify'])

    async def test_bad_challenge_does_not_start_playback(self):
        with patch.object(spider, 'async_req', AsyncMock(return_value='{"error":1}')) as request:
            with self.assertRaisesRegex(ValueError, 'parameters unavailable'):
                await spider.get_douyu_stream_data.__wrapped__('123')
        request.assert_awaited_once()
