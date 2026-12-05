"""Strict, bounded v1 batch descriptor and payload verification primitives.

These primitives do not authorize or start downloads. Callers must independently
bind the expected infohash to an explicitly reviewed source release.
"""
from dataclasses import dataclass
import hashlib
import os
import stat
import unicodedata
from pathlib import Path

from .models import KuraError
from .torrent import decode, encode
from .torrentmeta import parse

# Verification retains file descriptors to detect changes until all pieces pass.
# Keep this below typical per-process descriptor limits.
MAX_FILES = 128
MAX_TOTAL_BYTES = 10000 * 1024**2
MAX_PATH_BYTES = 1024
MAX_PATH_DEPTH = 16
# Exact known public endpoint already used by Kura's single-episode downloader.
# A familiar hostname alone does not make arbitrary ports or paths trustworthy.
PUBLIC_TRACKER_URLS = frozenset({"http://nyaa.tracker.wf:7777/announce"})


@dataclass(frozen=True)
class Batch:
    infohash: str
    name: str
    length: int
    piece_length: int
    pieces: bytes
    files: tuple
    sanitized: bytes


def inspect(data: bytes, expected_hash: str, max_bytes: int) -> Batch:
    # Restrict metadata to a deliberately small, unambiguous v1 subset. In
    # particular, do not let alternate UTF-8 names or paths differ from those
    # consumed by the downloader.
    root = decode(data)
    info = root.get(b"info") if isinstance(root, dict) else None
    allowed = {b"name", b"files", b"piece length", b"pieces", b"private", b"source"}
    if not isinstance(info, dict) or not set(info) <= (allowed | {b"length"}):
        raise KuraError("unsupported_torrent", "Expected a simple v1 torrent")
    if b"files" in info:
        files = info[b"files"]
        if not isinstance(files, list) or not files or len(files) > MAX_FILES:
            raise KuraError("unsafe_torrent", "Invalid batch file count")
        if any(not isinstance(f, dict) or set(f) != {b"length", b"path"} for f in files):
            raise KuraError("unsupported_torrent", "Extended file entries are not supported")
    elif b"length" not in info:
        raise KuraError("unsupported_torrent", "Missing payload")
    meta = parse(data)
    if meta.infohash != expected_hash:
        raise KuraError("hash_mismatch", "Descriptor does not match reviewed release infohash")
    if meta.private:
        raise KuraError("unsupported_torrent", "Private torrents are not supported")
    if (not 0 < meta.total_length <= min(max_bytes, MAX_TOTAL_BYTES) or
            meta.piece_length > 16 * 1024**2 or any(f.length <= 0 for f in meta.files)):
        raise KuraError("unsafe_torrent", "Invalid batch size or piece length")
    # Reject names with platform-ambiguous or hidden components.
    seen, prefixes = set(), set()
    for f in meta.files:
        if len(f.path) > MAX_PATH_DEPTH or len("/".join(f.path).encode("utf-8")) > MAX_PATH_BYTES:
            raise KuraError("unsafe_torrent", "Batch path exceeds limits")
        for component in f.path:
            if (len(component.encode("utf-8")) > 240 or component[0] in ".-" or
                    ":" in component or component.endswith((".", " ")) or
                    component.casefold().endswith(".aria2")):
                raise KuraError("unsafe_torrent", "Unsafe batch path component")
        # Reject collisions on common case-insensitive and Unicode-normalizing filesystems.
        path = tuple(unicodedata.normalize("NFD", c).casefold() for c in f.path)
        if path in seen or path in prefixes or any(path[:i] in seen for i in range(1, len(path))):
            raise KuraError("unsafe_torrent", "Ambiguous batch paths")
        seen.add(path)
        prefixes.update(path[:i] for i in range(1, len(path)))
    return Batch(meta.infohash, meta.name, meta.total_length, meta.piece_length,
                 meta.pieces, meta.files, encode({b"info": info}))


def policy_descriptor(data: bytes, policy) -> tuple[bytes, str]:
    """Classify before DHT; retain only credential-free announce provenance for resume.

    The downloader still receives only the info dictionary. An info-only descriptor
    cannot prove the original announce provenance and is intentionally rejected.
    """
    from . import protect
    if not policy.has_denylist or not policy.has_protected_list:
        raise KuraError("invalid_policy", "Both protection policy files are required")
    meta, verdict = protect.classify_bytes(data, policy)
    if meta is None or verdict.protected:
        raise KuraError("protected_torrent", "Torrent is protected or unclassifiable",
                        reasons=list(verdict.reasons))
    if not meta.announce_urls or not all(
            protect.public_tracker_url(u) and u in PUBLIC_TRACKER_URLS
            for u in meta.announce_urls):
        raise KuraError("protected_torrent", "Missing, credentialed or unknown announce data")
    # The info dictionary must be preserved byte-for-byte to preserve its hash.
    # Arbitrary source tags can contain credentials and cannot safely be persisted.
    if meta.source is not None:
        raise KuraError("protected_torrent", "Source-tagged torrents cannot be safely retained")
    if any(protect.path_protected(policy, '/'.join(f.path)) for f in meta.files):
        raise KuraError("protected_torrent", "Torrent contains a protected path")
    root = decode(data)
    safe = encode({b'info': root[b'info'], b'announce-list':
                   [[u.encode('utf-8')] for u in meta.announce_urls]})
    return safe, meta.infohash


def check_resume_tree(batch: Batch, directory: Path, resume: bool) -> None:
    """Reject anything except expected, unlinked payloads and the control file."""
    expected = {tuple(f.path): f.length for f in batch.files}
    dirs = {p[:i] for p in expected for i in range(1, len(p))}
    control = (batch.name + ".aria2",)
    for parent, names, files in os.walk(directory, followlinks=False):
        rel = Path(parent).relative_to(directory).parts
        for name in names + files:
            path = Path(parent) / name
            parts = (*rel, name)
            st = path.lstat()
            if not resume:
                raise KuraError("destination_not_empty", "Existing data requires explicit resume")
            if stat.S_ISDIR(st.st_mode) and parts in dirs:
                continue
            if (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and
                    (parts == control or (parts in expected and st.st_size <= expected[parts]))):
                continue
            raise KuraError("unsafe_path", "Unexpected or unsafe resume data")


def allocated_bytes(batch: Batch, directory: Path) -> int:
    """Credit only allocated blocks of validated, expected regular partial files."""
    check_resume_tree(batch, directory, True)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    dirflags = flags | os.O_DIRECTORY
    rootfd = None
    total = 0
    try:
        if not directory.is_absolute() or '..' in directory.parts:
            raise KuraError("unsafe_path", "Batch destination must be absolute")
        rootfd = os.open('/', dirflags)
        for component in directory.parts[1:]:
            nxt = os.open(component, dirflags, dir_fd=rootfd)
            os.close(rootfd)
            rootfd = nxt
        for item in batch.files:
            parent = os.dup(rootfd)
            try:
                try:
                    for component in item.path[:-1]:
                        nxt = os.open(component, dirflags, dir_fd=parent)
                        os.close(parent)
                        parent = nxt
                    fd = os.open(item.path[-1], flags, dir_fd=parent)
                except FileNotFoundError:
                    continue
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > item.length:
                        raise KuraError("unsafe_path", "Unsafe or oversized partial payload")
                    total += min(item.length, st.st_size, st.st_blocks * 512)
                finally:
                    os.close(fd)
            finally:
                os.close(parent)
        return total
    except OSError as e:
        raise KuraError("unsafe_path", "Unsafe batch destination or partial payload") from e
    finally:
        if rootfd is not None:
            os.close(rootfd)


def verify(batch: Batch, directory: Path) -> dict:
    """Verify the concatenated piece stream and hash every regular payload file.

    Open each component relative to a directory fd, without following symlinks.
    This does not substitute for isolating the job directory from other writers.
    """
    if not directory.is_absolute():
        raise KuraError("unsafe_path", "Batch destination must be absolute")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    dirflags = flags | os.O_DIRECTORY
    rootfd = None
    opened = []
    try:
        # Walk even the destination's ancestors without following symlinks.
        rootfd = os.open("/", dirflags)
        for component in directory.parts[1:]:
            nxt = os.open(component, dirflags, dir_fd=rootfd)
            os.close(rootfd)
            rootfd = nxt
        # aria2 may exit successfully while a control file remains.
        try:
            os.stat(batch.name + ".aria2", dir_fd=rootfd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise KuraError("verification_failed", "aria2 control file remains")
        for item in batch.files:
            parent = os.dup(rootfd)
            try:
                for component in item.path[:-1]:
                    nxt = os.open(component, dirflags, dir_fd=parent)
                    os.close(parent)
                    parent = nxt
                fd = os.open(item.path[-1], flags, dir_fd=parent)
            finally:
                os.close(parent)
            opened.append(fd)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != item.length:
                raise KuraError("verification_failed", "Batch file is not an exact regular payload")
        piece = hashlib.sha1()
        piece_used = piece_index = 0
        evidence = []
        snapshots = []
        for item, fd in zip(batch.files, opened):
            before = os.fstat(fd)
            digest = hashlib.sha256()
            remaining = item.length
            while remaining:
                chunk = os.read(fd, min(1024 * 1024, remaining, batch.piece_length - piece_used))
                if not chunk:
                    raise KuraError("verification_failed", "Batch file is incomplete")
                digest.update(chunk)
                piece.update(chunk)
                remaining -= len(chunk)
                piece_used += len(chunk)
                if piece_used == batch.piece_length:
                    if piece.digest() != batch.pieces[piece_index:piece_index + 20]:
                        raise KuraError("verification_failed", "Downloaded piece hash mismatch")
                    piece_index += 20
                    piece, piece_used = hashlib.sha1(), 0
            after = os.fstat(fd)
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise KuraError("verification_failed", "Batch file changed during verification")
            snapshots.append((after.st_size, after.st_mtime_ns, after.st_ctime_ns))
            evidence.append({"path": str(directory.joinpath(*item.path)),
                             "size_bytes": item.length, "sha256": digest.hexdigest()})
        if piece_used:
            if piece.digest() != batch.pieces[piece_index:piece_index + 20]:
                raise KuraError("verification_failed", "Downloaded piece hash mismatch")
            piece_index += 20
        if piece_index != len(batch.pieces):
            raise KuraError("verification_failed", "Not all torrent pieces were verified")
        for item, fd, snapshot in zip(batch.files, opened, snapshots):
            current = os.fstat(fd)
            if (current.st_nlink != 1 or
                    (current.st_size, current.st_mtime_ns, current.st_ctime_ns) != snapshot):
                raise KuraError("verification_failed", "Batch file changed during verification")
            parent = os.dup(rootfd)
            try:
                for component in item.path[:-1]:
                    nxt = os.open(component, dirflags, dir_fd=parent)
                    os.close(parent)
                    parent = nxt
                check = os.open(item.path[-1], flags, dir_fd=parent)
                try:
                    st = os.fstat(check)
                    if (st.st_dev, st.st_ino) != (current.st_dev, current.st_ino):
                        raise KuraError("verification_failed", "Batch path changed during verification")
                finally:
                    os.close(check)
            finally:
                os.close(parent)
        return {"kind": "torrent_batch", "files": evidence, "pieces_verified": piece_index // 20}
    except OSError as e:
        raise KuraError("verification_failed", "Batch payload missing or unsafe") from e
    finally:
        for fd in opened:
            os.close(fd)
        if rootfd is not None:
            os.close(rootfd)
