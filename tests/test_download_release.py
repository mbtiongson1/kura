import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from kura import batch, downloader
from kura.core import Core
from kura.models import KuraError
from kura.provider import Nyaa
from kura.store import Store
from kura.torrent import encode


class WholeRelease(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.patch = patch('kura.safety.private_root', return_value=self.root / 'state')
        self.patch.start()
        self.store = Store(self.root / 'state')
        self.entries = [(('one',), b'a' * 10000), (('sub', 'two'), b'b' * 20000)]
        self.raw = self.descriptor(self.entries)
        self.expected = self.inspect(self.raw).infohash
        self.supervision = patch('kura.downloader.require_release_supervision')
        self.supervision.start()
        self.isolation = patch('kura.downloader.require_release_isolation')
        self.isolation.start()
        self.denylist = self.root / 'denylist'
        self.protected = self.root / 'protected'
        self.denylist.write_text('# explicit policy\n')
        self.protected.write_text('# explicit policy\n')
        class Provider:
            def descriptor_by_id(inner, value):
                assert value == '123'
                return self.raw
        owner = self
        class TestCore(Core):
            def download_release(inner, *args, **kwargs):
                kwargs.setdefault('denylist', owner.denylist)
                kwargs.setdefault('protected', owner.protected)
                return super().download_release(*args, **kwargs)
        self.core = TestCore(self.store, Provider())

    def tearDown(self):
        self.store.db.close()
        self.isolation.stop()
        self.supervision.stop()
        self.patch.stop()
        self.tmp.cleanup()

    def descriptor(self, entries, extra=None):
        payload = b''.join(data for _, data in entries)
        info = {b'name': b'Batch', b'files': [{b'path': [p.encode() for p in path],
                 b'length': len(data)} for path, data in entries], b'piece length': 16384,
                b'pieces': b''.join(hashlib.sha1(payload[i:i+16384]).digest()
                                    for i in range(0, len(payload), 16384))}
        info.update(extra or {})
        return encode({b'info': info, b'announce': b'http://nyaa.tracker.wf:7777/announce'})

    def inspect(self, raw):
        from kura.torrent import decode
        return batch.inspect(raw, hashlib.sha1(encode(decode(raw)[b'info'])).hexdigest(), 1000000)

    def test_full_flow_and_receipt(self):
        args_seen = []
        entries = self.entries
        class Process:
            def __init__(self, args, **kw):
                args_seen.extend(args)
                directory = Path(next(a[6:] for a in args if a.startswith('--dir=')))
                for parts, content in entries:
                    path = directory.joinpath('Batch', *parts)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                self.code = 0
            def wait(self, timeout=None): return self.code
            def poll(self): return self.code
        with patch('kura.downloader.shutil.which', return_value='/usr/bin/aria2c'), \
             patch('kura.downloader.subprocess.Popen', Process):
            result = self.core.download_release('123', {}, yes=True, expected_infohash=self.expected)
        self.assertEqual(result['state'], 'complete')
        evidence = result['evidence']
        self.assertEqual(evidence['pieces_verified'], 2)
        self.assertEqual([x['sha256'] for x in evidence['files']],
                         [hashlib.sha256(v).hexdigest() for _, v in entries])
        self.assertTrue(all({'path', 'size_bytes', 'sha256'} <= set(f) for f in evidence['files']))
        self.assertTrue(all('http:' not in a and 'secret' not in a for a in args_seen))
        self.assertIn('--bt-exclude-tracker=*', args_seen)
        self.assertEqual(self.store.jobs()[0]['state'], 'complete')
        with self.assertRaises(KuraError):
            self.core.download_release('123', {}, yes=True, expected_infohash=self.expected)

    def test_failure_and_resume(self):
        with patch('kura.downloader.run', side_effect=KuraError('download_failed', 'no')):
            with self.assertRaises(KuraError): self.core.download_release('123', {}, yes=True, expected_infohash=self.expected)
        self.assertEqual(self.store.jobs()[0]['state'], 'failed')
        with self.assertRaises(KuraError) as err:
            self.core.download_release('123', {}, yes=True, resume=True, expected_infohash='0' * 40)
        self.assertEqual(err.exception.code, 'resume_mismatch')
        with self.store.db:
            self.store.db.execute('UPDATE descriptors SET value=? WHERE infohash=?',
                                  (self.descriptor([(('other',), b'bad')]), self.expected))
        with self.assertRaises(KuraError) as err:
            self.core.download_release('123', {}, yes=True, resume=True, expected_infohash=self.expected)
        self.assertEqual(err.exception.code, 'hash_mismatch')
        with self.store.db:
            self.store.db.execute('UPDATE descriptors SET value=? WHERE infohash=?', (self.raw, self.expected))
        with patch.object(self.core.provider, 'descriptor_by_id', side_effect=AssertionError('network')):
            with patch('kura.downloader.run', return_value={'files': []}):
                self.assertEqual(self.core.download_release('123', {}, yes=True, resume=True, expected_infohash=self.expected)['state'], 'complete')

    def test_reviewed_hash_required_and_descriptor_swap_rejected(self):
        plan = self.core.download_release('123', {}, dry_run=True)
        self.assertEqual(plan['infohash'], self.expected)
        for kwargs in ({'yes': True}, {'confirm': lambda plan: True},
                       {'yes': True, 'expected_infohash': 'bad'},
                       {'yes': True, 'expected_infohash': 'g' * 40}):
            with self.subTest(kwargs=kwargs), self.assertRaises(KuraError):
                self.core.download_release('123', {}, **kwargs)
        swapped = self.descriptor([(('other',), b'altered')])
        with patch.object(self.core.provider, 'descriptor_by_id', return_value=swapped), \
             patch('kura.downloader.run') as run:
            with self.assertRaises(KuraError) as err:
                self.core.download_release('123', {}, yes=True, expected_infohash=self.expected)
            self.assertEqual(err.exception.code, 'hash_mismatch')
            run.assert_not_called()
        self.assertEqual(self.store.jobs(), [])

    def test_resume_allocated_blocks_and_unsafe_files(self):
        torrent = self.inspect(self.raw)
        base = self.root / 'partials'
        (base / 'Batch' / 'sub').mkdir(parents=True)
        one = base / 'Batch' / 'one'
        two = base / 'Batch' / 'sub' / 'two'
        one.write_bytes(b'a' * 10000)
        with two.open('wb') as f:
            f.truncate(20000)  # sparse bytes are not credited as allocated
        expected = sum(min(item.length, path.stat().st_size, path.stat().st_blocks * 512)
                       for item, path in zip(torrent.files, (one, two)))
        self.assertEqual(batch.allocated_bytes(torrent, base), expected)
        with patch('kura.downloader.shutil.which', return_value='/usr/bin/aria2c'), \
             patch('kura.downloader.shutil.disk_usage') as usage:
            usage.return_value.free = torrent.length - expected + downloader.RESERVE - 1
            with self.assertRaises(KuraError) as err:
                downloader.run(torrent, base, self.store.root, whole_release=True)
            self.assertEqual(err.exception.code, 'insufficient_space')
            self.assertEqual(err.exception.details['allocated_bytes'], expected)
        two.write_bytes(b'x' * 20001)
        with self.assertRaises(KuraError): batch.allocated_bytes(torrent, base)
        two.unlink(); two.symlink_to(one)
        with self.assertRaises(KuraError): batch.allocated_bytes(torrent, base)

    def test_platform_refusal(self):
        self.supervision.stop()
        try:
            with patch('kura.downloader.sys.platform', 'darwin'):
                with self.assertRaises(KuraError) as err:
                    self.core.download_release('123', {}, yes=True, expected_infohash=self.expected)
                self.assertEqual(err.exception.code, 'unsupported_platform')
                self.assertEqual(self.store.jobs(), [])
                self.assertEqual(self.core.download_release('123', {}, dry_run=True)['state'], 'planned')
        finally:
            self.supervision.start()

    def test_policy_fail_closed_and_no_download(self):
        from kura.torrent import decode
        from kura.protect import load_policy
        from kura import batch
        policy = load_policy(self.denylist, self.protected)
        root = decode(self.raw)
        for url in (b'https://unknown.example/announce',
                    b'https://user:password@nyaa.tracker.wf/announce',
                    b'https://nyaa.tracker.wf/secret/announce',
                    b'https://nyaa.tracker.wf/announce?key=secret', b'not a url'):
            root[b'announce'] = url
            with self.subTest(url=url), self.assertRaises(KuraError):
                batch.policy_descriptor(encode(root), policy)
        root.pop(b'announce')
        with self.assertRaises(KuraError): batch.policy_descriptor(encode(root), policy)
        with self.assertRaises(KuraError):
            batch.policy_descriptor(self.descriptor(self.entries, {b'source': b'secret'}), policy)
        for deny, protected, extra in [('nyaa.tracker.wf\n', '', {}),
                                      ('source:secret\n', '', {b'source': b'secret'}),
                                      ('', self.expected + '\n', {}),
                                      ('', 'path:Batch/sub\n', {}),
                                      ('', '', {b'private': 1})]:
            self.denylist.write_text(deny); self.protected.write_text(protected)
            raw = self.descriptor(self.entries, extra)
            with self.subTest(deny=deny, protected=protected, extra=extra), self.assertRaises(KuraError):
                batch.policy_descriptor(raw, load_policy(self.denylist, self.protected))
        self.denylist.write_text('not a host!\n')
        with self.assertRaises(KuraError): self.core.download_release('123', {}, dry_run=True)
        with self.assertRaises(KuraError):
            Core.download_release(self.core, '123', {}, dry_run=True)
        self.denylist.unlink()
        with self.assertRaises(KuraError): self.core.download_release('123', {}, dry_run=True)

    def test_resume_rechecks_policy_against_retained_provenance(self):
        with patch('kura.downloader.run', side_effect=KuraError('download_failed', 'no')):
            with self.assertRaises(KuraError):
                self.core.download_release('123', {}, yes=True, expected_infohash=self.expected)
        saved = self.store.descriptor(self.expected)
        self.assertIn(b'nyaa.tracker.wf', saved)
        with self.assertRaises(KuraError) as err:
            self.core.download_release('123', {}, yes=True, resume=True)
        self.assertEqual(err.exception.code, 'confirmation_required')
        self.denylist.write_text('nyaa.tracker.wf\n')
        with patch('kura.downloader.run') as run:
            with self.assertRaises(KuraError) as err:
                self.core.download_release('123', {}, yes=True, resume=True, expected_infohash=self.expected)
            self.assertEqual(err.exception.code, 'protected_torrent')
            run.assert_not_called()

    def test_unavailable_isolation_blocks_acquisition(self):
        self.isolation.stop()
        try:
            with patch('kura.downloader.run') as run:
                with self.assertRaises(KuraError) as err:
                    self.core.download_release('123', {}, yes=True, expected_infohash=self.expected)
                self.assertEqual(err.exception.code, 'isolation_unavailable')
                run.assert_not_called()
                self.assertEqual(self.store.jobs(), [])
            with self.assertRaises(KuraError):
                downloader.require_release_isolation()
        finally:
            self.isolation.start()

    def test_bad_metadata_and_collisions(self):
        for paths in [[(('..',), b'x')], [(('A',), b'x'), (('a',), b'y')],
                      [(('a',), b'x'), (('A', 'b'), b'y')], [(('a/b',), b'x')]]:
            with self.subTest(paths=paths), self.assertRaises(KuraError):
                self.inspect(self.descriptor(paths))
        with self.assertRaises(KuraError): self.inspect(self.descriptor(self.entries, {b'private': 1}))
        with self.assertRaises(KuraError): self.inspect(self.descriptor(self.entries, {b'pieces': b'x'}))

    def test_size_count_and_single_file(self):
        with self.assertRaises(KuraError):
            self.inspect(self.descriptor([((str(i),), b'x') for i in range(batch.MAX_FILES + 1)]))
        raw = self.descriptor(self.entries)
        with self.assertRaises(KuraError):
            batch.inspect(raw, self.inspect(raw).infohash, 100)
        payload = b'hello'
        info = {b'name': b'one.mkv', b'length': len(payload), b'piece length': 16384,
                b'pieces': hashlib.sha1(payload).digest()}
        raw = encode({b'info': info})
        torrent = self.inspect(raw)
        (self.root / 'one.mkv').write_bytes(payload)
        self.assertEqual(batch.verify(torrent, self.root)['files'][0]['sha256'],
                         hashlib.sha256(payload).hexdigest())

    def test_symlink_hardlink_and_corruption(self):
        torrent = self.inspect(self.raw)
        base = self.root / 'target'
        (base / 'Batch' / 'sub').mkdir(parents=True)
        one = base / 'Batch' / 'one'
        two = base / 'Batch' / 'sub' / 'two'
        one.write_bytes(self.entries[0][1]); two.write_bytes(self.entries[1][1])
        self.assertEqual(batch.verify(torrent, base)['pieces_verified'], 2)
        two.write_bytes(b'c' * len(self.entries[1][1]))
        with self.assertRaises(KuraError): batch.verify(torrent, base)
        two.unlink(); two.symlink_to(one)
        with self.assertRaises(KuraError): batch.check_resume_tree(torrent, base, True)
        two.unlink(); os.link(one, two)
        with self.assertRaises(KuraError): batch.check_resume_tree(torrent, base, True)

    def test_provider_pacing_and_url(self):
        class Limiter:
            calls = []
            def acquire(self, budget): self.calls.append('acquire')
            def done(self): self.calls.append('done')
        limiter = Limiter()
        with patch('kura.provider.fetch', return_value=self.raw) as fetch:
            self.assertEqual(Nyaa(limiter).descriptor_by_id('123'), self.raw)
            self.assertEqual(limiter.calls, ['acquire', 'done'])
            self.assertEqual(fetch.call_args.args[0], 'https://nyaa.si/download/123.torrent')
            with self.assertRaises(KuraError): Nyaa(limiter).descriptor_by_id('../1')


if __name__ == '__main__': unittest.main()
