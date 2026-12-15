"""Mocked network checks: bounded retries, no mirror, verified atomic output."""
import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import artifacts  # noqa: E402


URL = 'https://download.postgresql.org/test.rpm'
PAYLOAD = b'verified rpm fixture'


class DownloadRetryTests(unittest.TestCase):
    def download(self, failures, payload=PAYLOAD, size=None, digest=None):
        response = io.BytesIO(payload)
        response.geturl = lambda: URL
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(artifacts.urllib.request, 'build_opener') as build, \
                patch.object(artifacts.time, 'sleep') as sleep:
            opener = build.return_value
            opener.open.side_effect = [*failures, response]
            output = Path(directory) / 'test.rpm'
            error = None
            try:
                artifacts.download(URL, output, len(PAYLOAD) if size is None else size,
                                   digest or hashlib.sha256(PAYLOAD).hexdigest())
            except (OSError, URLError, artifacts.LockError) as exc:
                error = exc
            if error is None:
                self.assertEqual(output.read_bytes(), PAYLOAD)
            else:
                self.assertFalse(output.exists())
            self.assertFalse(list(Path(directory).glob('*.partial')))
            for call in opener.open.call_args_list:
                self.assertEqual(call.args[0].full_url, URL)
            return error, opener.open.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_transient_errors_retry_three_attempts(self):
        for failure in (URLError('connection reset'), TimeoutError(),
                        HTTPError(URL, 429, 'rate limited', {}, None),
                        HTTPError(URL, 503, 'unavailable', {}, None)):
            error, attempts, delays = self.download([failure, failure])
            self.assertIsNone(error)
            self.assertEqual((attempts, delays), (3, [1, 2]))
            error, attempts, delays = self.download([failure] * 3)
            self.assertIsNotNone(error)
            self.assertEqual((attempts, delays), (3, [1, 2]))

    def test_other_4xx_never_retry(self):
        for code in (400, 401, 403, 404, 408, 410):
            error, attempts, delays = self.download([HTTPError(URL, code, 'refused', {}, None)])
            self.assertIsNotNone(error)
            self.assertEqual((attempts, delays), (1, []))

    def test_every_successful_attempt_checks_size_and_sha(self):
        transient = URLError('connection reset')
        for payload, digest in ((b'short', None), (PAYLOAD + b'extra', None), (PAYLOAD, '0' * 64)):
            error, attempts, delays = self.download([transient], payload=payload, digest=digest)
            self.assertIsInstance(error, artifacts.LockError)
            self.assertEqual((attempts, delays), (2, [1]))


if __name__ == '__main__':
    unittest.main()
