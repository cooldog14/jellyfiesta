import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient

import app


class OctoTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app.app)
        self.addCleanup(self.client.close)
        self.calls = []
        self.enterContext(patch.dict(os.environ, OCTO_URL='http://cache', OCTO_DOWNLOAD_URL='http://stage',
                                    SUBSONIC_USERNAME='listener', SUBSONIC_PASSWORD='test'))
        async_client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, 'AsyncClient', lambda **kw: async_client(
            transport=httpx.MockTransport(self.handle), **kw)))
        self.match = self.enterContext(patch.object(app, 'best_match', return_value={'videoId': 'fallback'}))
        self.yt = self.enterContext(patch.object(app, '_proxy_audio_with_retry', return_value=app.Response(b'yt')))

    def handle(self, request):
        self.assertEqual(request.method, 'POST')
        self.assertFalse(request.url.query)
        form = parse_qs(request.content.decode())
        self.assertEqual(form['f'], ['json'])
        self.calls.append((request.url.host, request.url.path, form.get('id')))
        if request.url.path == '/rest/search3':
            songs = [{'id': 'ext-deezer-song-12', 'title': 'Track', 'artist': 'Artist', 'duration': 181}]
            return httpx.Response(200, json={'subsonic-response': {'searchResult3': {'song': songs}}})
        if form['id'] == ['ext-deezer-song-13']:
            return httpx.Response(200, json={'subsonic-response': {'status': 'failed'}})
        if 'range' in request.headers:
            self.assertEqual(request.headers['range'], 'bytes=1-3')
            return httpx.Response(206, content=b'LaC', headers={'content-type': 'audio/flac', 'content-range': 'bytes 1-3/4'})
        return httpx.Response(200, content=b'fLaC', headers={'content-type': 'audio/flac'})

    def test_exact_id_and_seek(self):
        uri = '/stream?title=Track&deezer_id=12'
        response = self.client.get(uri, headers={'range': 'bytes=1-3'})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b'LaC')
        self.assertEqual(response.headers['content-range'], 'bytes 1-3/4')
        self.assertEqual(self.calls, [('cache', '/rest/stream', ['ext-deezer-song-12'])])
        head = self.client.head(uri)
        self.assertEqual(head.content, b'')
        self.assertEqual(head.headers['content-length'], '4')
        self.assertEqual(head.headers['content-type'], 'audio/flac')
        self.match.assert_not_called()

    def test_search_and_wrong_recording(self):
        uri = '/stream?artist=Artist&title=Track&duration='
        self.assertEqual(self.client.get(uri + '180').content, b'fLaC')
        self.assertEqual(self.client.get(uri + '220').content, b'yt')
        self.yt.assert_awaited_once()

    def test_provider_error_falls_back_only_for_playback(self):
        self.assertEqual(self.client.get('/stream?title=Track&deezer_id=13').content, b'yt')
        self.assertEqual(self.client.post('/download?deezer_id=13').status_code, 502)
        self.yt.assert_awaited_once()

    def test_download_uses_permanent_instance(self):
        self.assertEqual(self.client.post('/download?deezer_id=12').status_code, 200)
        self.assertEqual(self.calls, [('stage', '/rest/stream', ['ext-deezer-song-12'])])
        self.match.assert_not_called()
