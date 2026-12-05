import hashlib
from pathlib import Path

import pytest

from kura.batch import inspect, verify, MAX_FILES
from kura.models import KuraError
from kura.torrent import encode


def descriptor(entries, pieces_data=None):
    data = b"".join(data for _, data in entries) if pieces_data is None else pieces_data
    info = {b"name": b"Batch", b"files": [
        {b"path": [part.encode() for part in path], b"length": len(content)}
        for path, content in entries], b"piece length": 16384,
        b"pieces": b"".join(hashlib.sha1(data[i:i+16384]).digest()
                            for i in range(0, len(data), 16384))}
    return encode({b"info": info}), hashlib.sha1(encode(info)).hexdigest()


def test_cross_file_pieces_and_hashes(tmp_path):
    entries = [(('nested', 'one.mkv'), b'a' * 10000), (('two.mkv',), b'b' * 10000)]
    raw, ih = descriptor(entries)
    batch = inspect(raw, ih, 30000)
    for components, content in entries:
        path = tmp_path.joinpath('Batch', *components)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    evidence = verify(batch, tmp_path)
    assert evidence['kind'] == 'torrent_batch'
    assert evidence['pieces_verified'] == 2
    assert evidence['files'] == [
        {'path': str(tmp_path.joinpath('Batch', *p)), 'size_bytes': len(d),
         'sha256': hashlib.sha256(d).hexdigest()} for p, d in entries]
    tmp_path.joinpath('Batch', 'two.mkv').write_bytes(b'c' * 10000)
    with pytest.raises(KuraError, match='piece hash'):
        verify(batch, tmp_path)


@pytest.mark.parametrize('path', [('../escape',), ('x/y',), ('.hidden',), ('a\\b',)])
def test_bad_paths(path):
    raw, ih = descriptor([(path, b'x')])
    with pytest.raises(KuraError):
        inspect(raw, ih, 100)


@pytest.mark.parametrize('paths', [
    [('A',), ('a',)],
    [('Folder',), ('folder', 'item')],
    [('é',), ('e\u0301',)],
    [('item.aria2',)],
    [('name.',)],
    [tuple(['dir'] * 16 + ['item'])],
])
def test_ambiguous_or_excessive_paths(paths):
    raw, ih = descriptor([(p, b'x') for p in paths])
    with pytest.raises(KuraError):
        inspect(raw, ih, 100)


def test_limits_and_identity():
    raw, ih = descriptor([(('a',), b'123')])
    for expected, budget in [('0' * 40, 100), (ih, 2)]:
        with pytest.raises(KuraError):
            inspect(raw, expected, budget)
    raw, ih = descriptor([((str(i),), b'x') for i in range(MAX_FILES + 1)])
    with pytest.raises(KuraError):
        inspect(raw, ih, 10000)


def test_symlink_and_control_refused(tmp_path):
    raw, ih = descriptor([(('nested', 'a'), b'x')])
    batch = inspect(raw, ih, 100)
    (tmp_path / 'Batch').mkdir()
    (tmp_path / 'Batch' / 'nested').symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / 'a').write_bytes(b'x')
    with pytest.raises(KuraError):
        verify(batch, tmp_path)
    (tmp_path / 'Batch' / 'nested').unlink()
    (tmp_path / 'Batch' / 'nested').mkdir()
    (tmp_path / 'Batch' / 'nested' / 'a').write_bytes(b'x')
    (tmp_path / 'Batch.aria2').touch()
    with pytest.raises(KuraError):
        verify(batch, tmp_path)
