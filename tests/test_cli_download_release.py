"""Offline CLI contract tests for whole-release planning and fail-closed execution."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import patch

from kura import cli
from kura.models import KuraError
from kura.torrent import encode


def descriptor(payload=b'local test data', name=b'episode.mkv'):
    info = {b'name': name, b'length': len(payload), b'piece length': 16384,
            b'pieces': hashlib.sha1(payload).digest()}
    return encode({b'info': info, b'announce': b'http://nyaa.tracker.wf:7777/announce'}), hashlib.sha1(encode(info)).hexdigest()


class DownloadReleaseCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.raw, self.infohash = descriptor()
        self.deny = self.root / 'denylist'
        self.protected = self.root / 'protected'
        self.deny.write_text('# explicit policy\n')
        self.protected.write_text('# explicit policy\n')
        for target, value in [('kura.cli.private_root', self.root / 'state'),
                              ('kura.safety.private_root', self.root / 'state')]:
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = patch('kura.provider.Nyaa.descriptor_by_id', return_value=self.raw)
        self.fetch = p.start()
        self.addCleanup(p.stop)
        # Any accidental network access is a test failure, including paths outside the provider.
        p = patch('socket.socket', side_effect=AssertionError('network forbidden'))
        p.start()
        self.addCleanup(p.stop)

    def invoke(self, *args):
        out = io.StringIO()
        old_handler = signal.getsignal(signal.SIGTERM)
        old_umask = os.umask(0o077)
        try:
            with patch.object(sys, 'argv', ['kura', 'download-release', *args]), \
                 patch('sys.stdin', io.StringIO()), contextlib.redirect_stdout(out), \
                 contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_:
                    cli.main()
        finally:
            signal.signal(signal.SIGTERM, old_handler)
            os.umask(old_umask)
        result = json.loads(out.getvalue())
        self.assertEqual(set(result), {'schema_version', 'success', 'phase', 'data', 'error'})
        self.assertEqual(result['schema_version'], 1)
        self.assertEqual(result['success'], exit_.exception.code == 0)
        return exit_.exception.code, result

    def args(self):
        return ['--release-id', '123', '--denylist', str(self.deny), '--protected', str(self.protected), '--json']

    def assert_error(self, args, error, phase='download-release'):
        code, result = self.invoke(*args)
        self.assertEqual(code, 2)
        self.assertEqual(result['phase'], phase)
        self.assertEqual(result['error']['code'], error)
        self.assertTrue(result['error']['message'])
        return result

    def test_required_policy_inputs_and_expected_hash(self):
        for missing in ('--denylist', '--protected'):
            args = self.args()
            pos = args.index(missing)
            del args[pos:pos+2]
            self.assert_error(args + ['--dry-run'], 'invalid_arguments', 'arguments')
        self.assert_error(self.args() + ['--yes'], 'confirmation_required')
        self.assert_error(self.args() + ['--expected-infohash', self.infohash], 'confirmation_required')
        self.fetch.assert_called_once_with('123')  # Confirmation follows descriptor review.
        self.fetch.reset_mock()
        for bad in ('bad', 'g' * 40):
            self.assert_error(self.args() + ['--yes', '--expected-infohash', bad], 'invalid_arguments')
        self.deny.unlink()
        self.assert_error(self.args() + ['--dry-run'], 'invalid_policy')
        self.fetch.assert_not_called()

    def test_dry_run_json_plan_and_no_acquisition(self):
        with patch('kura.downloader.run') as run, patch('kura.downloader.require_release_isolation') as isolation:
            code, result = self.invoke(*(self.args() + ['--dry-run']))
        self.assertEqual(code, 0)
        self.assertEqual(result['phase'], 'download-release')
        self.assertIsNone(result['error'])
        plan = result['data']
        self.assertEqual((plan['state'], plan['release_id'], plan['infohash']), ('planned', '123', self.infohash))
        self.assertEqual(plan['files'], [{'path': 'episode.mkv', 'size_bytes': len(b'local test data')}])
        self.assertFalse(plan['resume'])
        self.assertEqual(len(plan['protection_policy_sha256']), 64)
        self.fetch.assert_called_once_with('123')
        run.assert_not_called()
        isolation.assert_not_called()
        self.assertFalse((self.root / 'state' / 'downloads').exists())

    def test_mismatched_descriptor_and_fail_closed_guards(self):
        with patch('kura.downloader.run') as run:
            self.assert_error(self.args() + ['--yes', '--expected-infohash', '0' * 40], 'hash_mismatch')
            with patch('kura.downloader.sys.platform', 'darwin'):
                self.assert_error(self.args() + ['--yes', '--expected-infohash', self.infohash], 'unsupported_platform')
            # Use a deterministic supported platform, but exercise the real isolation guard.
            with patch('kura.downloader.sys.platform', 'linux'):
                self.assert_error(self.args() + ['--yes', '--expected-infohash', self.infohash], 'isolation_unavailable')
            run.assert_not_called()
        self.assertFalse((self.root / 'state' / 'downloads').exists())

    def test_mocked_success_forwards_options_and_records_duplicate(self):
        evidence = {'files': [{'path': 'episode.mkv', 'size_bytes': len(b'local test data'),
                               'sha256': hashlib.sha256(b'local test data').hexdigest()}],
                    'pieces_verified': 1}
        args = self.args() + ['--yes', '--expected-infohash', self.infohash.upper(),
                              '--destination', 'private/cli-test', '--max-download-limit', '2M']
        # This exercises the CLI and persistence contract, not real acquisition or isolation.
        with patch('kura.downloader.require_release_supervision'), \
             patch('kura.downloader.require_release_isolation'), \
             patch('kura.downloader.run', return_value=evidence) as run:
            code, result = self.invoke(*args)
        self.assertEqual(code, 0)
        self.assertEqual(result['data']['state'], 'complete')
        self.assertEqual(result['data']['infohash'], self.infohash)
        self.assertEqual(result['data']['evidence'], evidence)
        self.assertEqual(run.call_args.kwargs['max_download_limit'], '2M')
        self.assertTrue(run.call_args.kwargs['whole_release'])
        self.assertEqual(run.call_args.args[1], self.root / 'state' / 'downloads' / 'cli-test' / self.infohash)
        self.assert_error(args + ['--resume'], 'duplicate')

    def test_resume_uses_retained_descriptor_and_rechecks_policy(self):
        args = self.args() + ['--yes', '--expected-infohash', self.infohash]
        self.assert_error(args + ['--resume'], 'no_resume')
        # Simulate a failed acquisition only; no child process or real acquisition runs.
        with patch('kura.downloader.require_release_supervision'), \
             patch('kura.downloader.require_release_isolation'), \
             patch('kura.downloader.run', side_effect=KuraError('download_failed', 'simulated')):
            self.assert_error(args, 'download_failed')
        self.assert_error(args, 'duplicate')
        self.assert_error(self.args() + ['--yes', '--resume', '--expected-infohash', '0' * 40], 'resume_mismatch')
        self.assert_error(args + ['--resume', '--destination', 'private/other'], 'resume_mismatch')
        with patch('kura.downloader.sys.platform', 'linux'), patch('kura.downloader.run') as run:
            self.assert_error(args + ['--resume'], 'isolation_unavailable')
            run.assert_not_called()
        self.fetch.reset_mock()
        code, result = self.invoke(*(self.args() + ['--resume', '--dry-run']))
        self.assertEqual(code, 0)
        self.assertTrue(result['data']['resume'])
        self.assertEqual(result['data']['infohash'], self.infohash)
        self.deny.write_text('nyaa.tracker.wf\n')
        with patch('kura.downloader.run') as run:
            self.assert_error(args + ['--resume'], 'protected_torrent')
            run.assert_not_called()
        self.fetch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
