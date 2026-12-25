"""Black-box tests against stock Git and a btrfs (reflink) filesystem, all in disposable repositories."""

from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import time
import unittest

from bench import ROOT, contents, environment


# Skip reason for every prewarming test: Linux has no prewarming yet.
PREWARM_SKIP = "prewarming is not supported on Linux yet"

# linux/fs.h: FS_IOC_FIEMAP is _IOWR('f', 11, struct fiemap).
FS_IOC_FIEMAP = 0xC020660B
FIEMAP_FLAG_SYNC = 0x1
FIEMAP_EXTENT_LAST = 0x1
FIEMAP_EXTENT_SHARED = 0x2000
FIEMAP_HEADER = struct.Struct("=QQIIII")  # start, length, flags, mapped, count, reserved
FIEMAP_EXTENT = struct.Struct("=QQQQQIIII")  # logical, physical, length, 2 reserved, flags, 3 reserved
FIEMAP_BATCH = 256


def filesystem(path):
    return subprocess.check_output(["stat", "-f", "-c", "%T", str(path)]).decode().strip()


def extents(path):
    """Return (logical, length, flags) for each extent of a regular file."""
    size = os.stat(path).st_size
    found = []
    with open(path, "rb") as stream:
        start = 0
        while start < size:
            buf = bytearray(FIEMAP_HEADER.size + FIEMAP_BATCH * FIEMAP_EXTENT.size)
            FIEMAP_HEADER.pack_into(buf, 0, start, size - start, FIEMAP_FLAG_SYNC, 0, FIEMAP_BATCH, 0)
            fcntl.ioctl(stream.fileno(), FS_IOC_FIEMAP, buf)
            mapped = FIEMAP_HEADER.unpack_from(buf, 0)[3]
            for i in range(mapped):
                offset = FIEMAP_HEADER.size + i * FIEMAP_EXTENT.size
                logical, _, length, _, _, flags, _, _, _ = FIEMAP_EXTENT.unpack_from(buf, offset)
                found.append((logical, length, flags))
            if mapped == 0 or found[-1][2] & FIEMAP_EXTENT_LAST:
                break
            start = found[-1][0] + found[-1][1]
    return found


def sharing(path):
    """Return (shared, total) bytes of file data. Shared bytes are reflinked with another inode."""
    shared = total = 0
    for _, length, flags in extents(path):
        total += length
        if flags & FIEMAP_EXTENT_SHARED:
            shared += length
    return shared, total


def assert_shared(test, path):
    shared, total = sharing(path)
    test.assertGreater(total, 0, f"{path} has no data extents")
    test.assertEqual(shared, total, f"{path}: {shared} of {total} bytes shared")


def assert_unshared(test, path):
    shared, _ = sharing(path)
    test.assertEqual(shared, 0, f"{path} shares {shared} bytes; Git should have written it")


class Worktrees(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory(prefix="sap-tests-")
        self.addCleanup(area.cleanup)
        self.base = Path(area.name).resolve()
        self.repo = self.base / "original repo"
        self.repo.mkdir()
        self.env = environment()
        self.env.pop("SAP_NO_POOL")
        self.git("init", "-q", "-b", "main")
        self.seed()

    def git(self, *args, cwd=None, fail=False):
        result = subprocess.run(
            ["git", *args], cwd=cwd or self.repo, env=self.env, capture_output=True, timeout=30
        )
        self.assertEqual(result.returncode != 0, fail, (args, result.stderr))
        return result

    def seed(self):
        (self.repo / "keep").write_bytes(b"01234567" * 32768)
        (self.repo / "file").write_text("one\n")
        (self.repo / "dir").mkdir()
        (self.repo / "dir" / "tool").write_text("#!/bin/sh\n")
        (self.repo / "dir" / "tool").chmod(0o755)
        (self.repo / "link").symlink_to("file")
        (self.repo / ".gitignore").write_text("cache/\n")
        self.commit()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "snapshot")

    def native(self, *args, cwd=None):
        result = self.git("sap", "new", *args, cwd=cwd)
        self.assertIn(b"reflink: ", result.stderr)
        self.assertEqual(list((self.repo / ".git").glob("sap-stage-*")), [])
        return result

    def compare(self, target):
        baseline = self.base / "baseline"
        self.git("worktree", "add", "--detach", str(baseline), "HEAD")
        self.assertEqual(contents(target), contents(baseline))
        for args in [("status", "--porcelain", "-z"), ("ls-files", "-s", "-z"), ("rev-parse", "HEAD")]:
            self.assertEqual(self.git(*args, cwd=target).stdout, self.git(*args, cwd=baseline).stdout)

    def enable_pool(self, branch="main"):
        self.git("sap", "warm", branch)
        pool = self.repo / ".git/sap-pool-v1"
        self.assertTrue((pool / "slot-0/ready").is_file())
        return pool

    def wait_for_tip(self, pool, branch="main"):
        tip = self.git("rev-parse", f"refs/heads/{branch}").stdout.strip()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if (pool / "slot-0/ready").read_bytes().startswith(tip + b" "):
                    return
            except FileNotFoundError:
                pass
            time.sleep(0.01)
        self.fail(f"spare did not refresh to {tip!r}: {list(pool.iterdir())}")

    def wait_for_workers(self, *calls):
        # The child has its own session. Wait for actual exit, including
        # cleanup, without assuming any particular refill latency.
        for result in calls:
            match = re.search(rb"sap: pool worker (\d+)", result.stderr)
            self.assertIsNotNone(match, result.stderr)
            pid = int(match[1])
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
            else:
                self.fail(f"refill worker {pid} did not exit")

    @unittest.skip(PREWARM_SKIP)
    def test_pool_is_opt_in_private_and_single_use(self):
        config = self.repo / ".git/config"
        self.git("config", "sap.poolSize", "3")  # old setting alone cannot opt in
        before_config = config.read_bytes()
        first = self.native("-b", "first", cwd=self.repo / "dir")
        self.assertNotIn(b"prewarmed checkout", first.stderr)
        self.assertNotIn(b"pool worker", first.stderr)
        self.assertFalse((self.repo / ".git/sap-pool-v1").exists())
        self.assertEqual(config.read_bytes(), before_config)
        self.git("sap", "warm", "main", cwd=self.repo / "dir")
        pool = self.enable_pool()
        self.assertEqual(self.git("hook", "list", "reference-transaction").stdout.count(b"sap-prewarm"), 1)
        self.assertEqual(pool.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(list(pool.glob("slot-*/ready"))), 1)
        self.assertEqual(self.git("sap", "list", "--porcelain").stdout.count(b"worktree "), 2)
        original = self.base / "original repo-first"
        (original / "file").write_text("unfinished\n")
        (self.repo / "file").write_text("two\n")
        self.git("add", "file")
        index = (self.repo / ".git/index").read_bytes()
        for i in (2, 3, 4):
            slot = pool / "slot-0"
            before = (slot / "tree/keep").stat().st_ino
            result = self.git("sap", "add", "-b", f"topic-{i}", f"../wt-{i}")
            self.assertIn(b"prewarmed checkout", result.stderr)
            target = self.base / f"wt-{i}"
            self.assertEqual((target / "keep").stat().st_ino, before)
            self.assertEqual((target / "file").read_text(), "one\n")
            self.assertFalse(self.git("status", "--porcelain", cwd=target).stdout)
            self.wait_for_workers(result)
            self.assertEqual(len(list(pool.glob("slot-*/ready"))), 1)
            self.assertNotEqual((slot / "tree/keep").stat().st_ino, before)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        self.git("sap", "remove", str(original), fail=True)
        self.assertEqual((original / "file").read_text(), "unfinished\n")
        self.git("sap", "cool", cwd=original)
        self.assertEqual(config.read_bytes(), before_config)
        self.assertFalse(pool.exists())
        self.assertEqual((original / "file").read_text(), "unfinished\n")

    @unittest.skip(PREWARM_SKIP)
    def test_warm_refreshes_on_pull_merge_and_reset_only_for_local_branch(self):
        peer = self.base / "peer"
        self.git("clone", "-q", "--no-local", self.repo, peer)
        self.git("remote", "add", "origin", peer)
        (peer / "file").write_text("from remote\n")
        self.git("commit", "-qam", "remote change", cwd=peer)
        pool = self.enable_pool()
        slot = pool / "slot-0"
        initial = slot.stat().st_ino
        self.git("fetch", "-q", "origin")
        self.assertEqual((slot / "tree/file").read_text(), "one\n")
        self.assertEqual(initial, slot.stat().st_ino)
        self.git("pull", "--ff-only", "origin", "main")
        self.wait_for_tip(pool)
        self.assertEqual((slot / "tree/file").read_text(), "from remote\n")
        initial = slot.stat().st_ino
        self.git("switch", "-qc", "other")
        (self.repo / "file").write_text("other\n")
        self.commit()
        other = self.native("-d", "../from-other")
        self.assertNotIn(b"pool worker", other.stderr)
        self.assertNotIn(b"prewarmed checkout", other.stderr)
        self.assertEqual((self.base / "from-other/file").read_text(), "other\n")
        self.assertEqual(initial, slot.stat().st_ino)
        self.git("switch", "-q", "main")
        self.git("merge", "--no-ff", "-qm", "merge other", "other")
        self.wait_for_tip(pool)
        self.assertEqual((slot / "tree/file").read_text(), "other\n")
        self.git("reset", "--hard", "HEAD^")
        self.wait_for_tip(pool)
        self.assertEqual((slot / "tree/file").read_text(), "from remote\n")

    @unittest.skip(PREWARM_SKIP)
    def test_warm_refreshes_a_different_branch_from_its_linked_worktree(self):
        branch = "feature/it's-$mine"
        other = self.base / "linked"
        self.git("worktree", "add", "-b", branch, other)
        (other / "file").write_text("linked\n")
        self.git("commit", "-qam", "linked change", cwd=other)
        pool = self.enable_pool(branch)
        self.assertEqual((pool / "slot-0/tree/file").read_text(), "linked\n")
        self.git("sap", "warm", "main", fail=True)
        (other / "file").write_text("next\n")
        self.git("commit", "-qam", "next change", cwd=other / "dir")
        self.wait_for_tip(pool, branch)
        hit = self.native("-d", "../hit", cwd=other)
        self.wait_for_workers(hit)
        self.assertIn(b"prewarmed checkout", hit.stderr)
        self.assertEqual((self.base / "hit/file").read_text(), "next\n")
        self.assertEqual((self.repo / "file").read_text(), "one\n")

    @unittest.skip(PREWARM_SKIP)
    def test_warm_missing_or_broken_executable_cannot_veto_commits(self):
        binary = self.base / "Sap's $local install" / "git-sap"
        binary.parent.mkdir()
        shutil.copy2(ROOT / "git-sap", binary)
        subprocess.run([binary, "warm", "main"], cwd=self.repo, env=self.env, check=True, capture_output=True)
        before = self.git("rev-parse", "HEAD").stdout.strip()
        binary.unlink()
        (self.repo / "file").write_text("missing\n")
        self.commit()
        binary.write_text("#!/bin/sh\nexit 42\n")
        binary.chmod(0o755)
        (self.repo / "file").write_text("broken\n")
        self.commit()
        self.assertEqual((self.repo / ".git/sap-pool-v1/slot-0/ready").read_bytes().split()[0], before)
        # A missed notification costs a normal checkout and repairs the spare.
        result = self.native("-d", "../fresh")
        self.wait_for_workers(result)
        self.assertNotIn(b"prewarmed checkout", result.stderr)
        self.assertEqual((self.base / "fresh/file").read_text(), "broken\n")
        self.git("sap", "cool")
        self.git("config", "--get", "hook.sap-prewarm.event", fail=True)

    @unittest.skip(PREWARM_SKIP)
    def test_warm_preserves_other_configured_and_traditional_hooks(self):
        traditional = self.repo / ".git/hooks/reference-transaction"
        traditional.write_text('#!/bin/sh\ncat >> "$TRADITIONAL"\n')
        traditional.chmod(0o755)
        self.env.update(TRADITIONAL=str(self.base / "old"), CONFIGURED=str(self.base / "named"))
        self.git("config", "hook.audit.command", 'cat >> "$CONFIGURED"; :')
        self.git("config", "hook.audit.event", "reference-transaction")
        config = (self.repo / ".git/config").read_bytes()
        original = traditional.read_bytes()
        pool = self.enable_pool()
        self.git("commit", "--allow-empty", "-qm", "notify")
        self.wait_for_tip(pool)
        tip = self.git("rev-parse", "HEAD").stdout.strip()
        for log in ["old", "named"]:
            self.assertIn(tip + b" refs/heads/main", (self.base / log).read_bytes())
        hit = self.native("-d", "../hit")
        self.wait_for_workers(hit)
        self.assertIn(b"prewarmed checkout", hit.stderr)
        self.git("sap", "cool")
        self.assertEqual(config, (self.repo / ".git/config").read_bytes())
        self.assertEqual(original, traditional.read_bytes())

    @unittest.skip(PREWARM_SKIP)
    def test_warm_respects_disabled_hooks(self):
        config = self.repo / ".git/config"
        original = config.read_bytes()
        keys = ["hook.sap-prewarm.enabled"]
        # Git 2.54 supports disabling named hooks. Later Git also lets
        # users disable every hook for an event.
        if b"hook.<event>.enabled" in self.git("help", "--config").stdout.splitlines():
            keys.append("hook.reference-transaction.enabled")
        for key in keys:
            with self.subTest(key=key):
                self.git("-c", f"{key}=false", "sap", "warm", "main", fail=True)
                self.assertEqual(config.read_bytes(), original)
                self.assertFalse((self.repo / ".git/sap-pool-v1").exists())

    @unittest.skip(PREWARM_SKIP)
    def test_warm_refuses_collisions_and_leaves_no_config_after_failure(self):
        config = self.repo / ".git/config"
        pool = self.repo / ".git/sap-pool-v1"
        original = config.read_bytes()
        for args in [("warm",), ("warm", "missing"), ("warm", "-bad"), ("warm", "main~1"),
                     ("warm", "main", "extra"), ("cool", "extra")]:
            self.git("sap", *args, fail=True)
        self.assertFalse(pool.exists())
        (self.repo / ".gitattributes").write_text("file filter=passthrough\n")
        self.commit()
        self.git("sap", "warm", "main", fail=True)
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse(pool.exists())
        self.git("config", "hook.sap-prewarm.command", "true")
        self.git("config", "hook.sap-prewarm.event", "reference-transaction")
        collision = config.read_bytes()
        self.git("sap", "warm", "main", fail=True)
        self.git("sap", "cool")
        self.assertFalse(pool.exists())
        self.assertEqual(config.read_bytes(), collision)

    @unittest.skip(PREWARM_SKIP)
    def test_warm_queued_updates_use_latest_commit_and_cool_wins(self):
        pool = self.enable_pool()
        with (pool / "worker.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for value in ["second", "third"]:
                (self.repo / "file").write_text(value)
                self.commit()
            self.assertEqual((pool / "slot-0/tree/file").read_text(), "one\n")
        self.wait_for_tip(pool)
        self.assertEqual((pool / "slot-0/tree/file").read_text(), "third")
        hit = self.native("-d", "../last")
        self.git("sap", "cool")
        self.wait_for_workers(hit)
        self.assertFalse(pool.exists())
        self.assertEqual((self.base / "last/file").read_text(), "third")

    @unittest.skip(PREWARM_SKIP)
    def test_cool_recovers_missing_pool_and_protects_edited_hooks(self):
        config = self.repo / ".git/config"
        original = config.read_bytes()
        pool = self.enable_pool()
        shutil.rmtree(pool)
        self.git("sap", "cool")
        self.assertEqual(config.read_bytes(), original)
        pool = self.enable_pool()
        cmd = self.git("config", "hook.sap-prewarm.command").stdout.decode().strip()
        self.git("config", "hook.sap-prewarm.command", cmd.replace("__notify", "another-command"))
        changed = config.read_bytes()
        self.git("sap", "cool", fail=True)
        self.assertEqual(config.read_bytes(), changed)
        self.assertTrue(pool.exists())
        self.git("config", "hook.sap-prewarm.command", cmd)
        self.git("config", "hook.sap-prewarm.enabled", "false")
        self.assertNotIn(b"pool worker", self.native("-d", "../disabled").stderr)
        self.git("sap", "cool")
        self.assertFalse(pool.exists())
        self.assertEqual(self.git("config", "hook.sap-prewarm.enabled").stdout, b"false\n")

    @unittest.skip(PREWARM_SKIP)
    def test_pool_rejects_modified_ignored_and_untracked_content(self):
        pool = self.enable_pool()
        slot = pool / "slot-0"
        for i, change in enumerate(("edit", "extra", "ignored", "symlink", "empty", "index", "mode", "tag")):
            with self.subTest(change=change):
                tree = slot / "tree"
                if change == "edit":
                    old = (tree / "file").stat().st_mtime_ns
                    (tree / "file").write_text("two\n")
                    os.utime(tree / "file", ns=(old, old))
                elif change == "extra":
                    (tree / "dir/new").write_text("extra")
                elif change == "ignored":
                    (tree / "cache").mkdir()
                    (tree / "cache/.env").write_text("private")
                elif change == "symlink":
                    shutil.rmtree(tree / "dir")
                    (tree / "dir").symlink_to(self.repo / "dir")
                elif change == "empty":
                    (tree / "dir/new").mkdir()
                elif change == "index":
                    (slot / "index").write_bytes(b"bad")
                elif change == "mode":
                    (tree / "keep").chmod(0o600 if (tree / "keep").stat().st_mode & 4 else 0o644)
                else:
                    os.setxattr(tree / "keep", "user.sap", b"private")
                result = self.native("-d", f"../wt{i}")
                self.wait_for_workers(result)
                self.assertIn(b"discarding spare", result.stderr)
                self.assertNotIn(b"prewarmed checkout", result.stderr)
                target = self.base / f"wt{i}"
                self.assertEqual(contents(target), contents(self.repo))
                self.assertFalse((target / "dir/new").exists())
                self.assertFalse((target / "dir").is_symlink())
                self.assertNotIn("user.sap", os.listxattr(target / "keep"))

    @unittest.skip(PREWARM_SKIP)
    def test_pool_ignores_age_and_tracks_main_and_checkout_rules(self):
        pool = self.enable_pool()
        slot = pool / "slot-0"
        os.utime(slot / "ready", (1, 1))
        aged = self.native("-d", "../aged")
        self.wait_for_workers(aged)
        self.assertIn(b"prewarmed checkout", aged.stderr)
        (self.repo / "file").write_text("new\n")
        self.commit()
        self.wait_for_tip(pool)
        self.assertEqual((slot / "tree/file").read_text(), "new\n")
        new = self.native("-d", "../next")
        self.wait_for_workers(new)
        self.assertIn(b"prewarmed checkout", new.stderr)
        self.assertEqual((self.base / "next/file").read_text(), "new\n")
        (self.repo / ".git/info/attributes").write_text("file text eol=crlf\n")
        converted = self.native("-d", "../converted")
        self.wait_for_workers(converted)
        self.assertIn(b"changed checkout attributes", converted.stderr)
        self.assertEqual((self.base / "converted/file").read_bytes(), b"new\r\n")
        hit = self.native("-d", "../hit")
        self.wait_for_workers(hit)
        self.assertIn(b"prewarmed checkout", hit.stderr)
        self.compare(self.base / "hit")
        hook = self.repo / ".git/hooks/post-checkout"
        hook.write_text("#!/bin/sh\ntouch hook-ran\n")
        hook.chmod(0o755)
        fallback = self.git("sap", "new", "-d", "../fallback")
        self.assertNotIn(b"pool worker", fallback.stderr)
        self.assertTrue((self.base / "fallback/hook-ran").exists())
        self.assertTrue((slot / "ready").exists())

    @unittest.skip(PREWARM_SKIP)
    def test_pool_checks_umask_and_shares_sha256_spares_with_linked_worktrees(self):
        self.repo = self.base / "sha256"
        self.repo.mkdir()
        self.git("init", "--object-format=sha256", "-q", "-b", "main")
        self.seed()
        pool = self.enable_pool()
        self.wait_for_workers(self.native("-d", "../first"))
        hit = self.native("-b", "linked", "../second", cwd=self.base / "first")
        self.wait_for_workers(hit)
        self.assertIn(b"prewarmed checkout", hit.stderr)
        self.compare(self.base / "second")
        umask = 0o022 if (pool / "slot-0/tree").stat().st_mode & 0o777 == 0o700 else 0o077
        changed = subprocess.run(
            ["git", "sap", "new", "-d", "../private"], cwd=self.repo,
            env=self.env, umask=umask, capture_output=True, check=True, timeout=30
        )
        self.wait_for_workers(changed)
        self.assertIn(b"different permissions", changed.stderr)
        self.assertEqual((self.base / "private/keep").stat().st_mode & 0o777, 0o666 & ~umask)

    @unittest.skip(PREWARM_SKIP)
    def test_pool_competing_claims_and_empty_fallback_never_wait_for_refill(self):
        pool = self.enable_pool()
        spares = {(s / "tree/keep").stat().st_ino for s in pool.glob("slot-*")}
        self.assertEqual(len(spares), 1)
        with (pool / "worker.lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with ThreadPoolExecutor(max_workers=4) as executor:
                results = list(executor.map(lambda i: self.git("sap", "new", "-d", f"../wt{i}"), range(4)))
            self.assertEqual(sum(b"prewarmed checkout" in r.stderr for r in results), 1)
            self.assertFalse(list(pool.glob("slot-*")))
        self.wait_for_workers(*results)
        self.assertEqual(len(list(pool.glob("slot-*/ready"))), 1)
        files = [self.base / f"wt{i}" / "keep" for i in range(4)]
        inodes = {file.stat().st_ino for file in files}
        self.assertEqual(len(inodes), 4)
        self.assertTrue(spares <= inodes)
        files[0].write_text("mine")
        for file in files[1:]:
            self.assertEqual(file.read_bytes(), (self.repo / "keep").read_bytes())

    @unittest.skip(PREWARM_SKIP)
    def test_pool_bypass_and_disable_leave_claimed_worktrees_alone(self):
        pool = self.enable_pool()
        self.wait_for_workers(self.native("-d", "../first"))
        for flag in ("SAP_NO_POOL", "SAP_NO_BULK"):
            self.env[flag] = "1"
            result = self.native("-d", f"../{flag}")
            self.env.pop(flag)
            self.assertNotIn(b"prewarmed checkout", result.stderr)
            self.assertNotIn(b"pool worker", result.stderr)
            self.assertEqual(len(list(pool.glob("slot-*"))), 1)
        self.git("sap", "cool")
        self.git("sap", "cool")
        disabled = self.native("-d", "../disabled")
        self.assertNotIn(b"prewarmed checkout", disabled.stderr)
        self.assertFalse(pool.exists())
        self.assertNotIn(b"pool worker", disabled.stderr)
        self.assertEqual(contents(self.base / "first"), contents(self.repo))

    @unittest.skip(PREWARM_SKIP)
    def test_pool_refuses_unowned_or_symlinked_storage(self):
        pool = self.repo / ".git/sap-pool-v1"
        outside = self.base / "outside"
        outside.mkdir(mode=0o700)
        (outside / "building").write_text("mine")
        pool.symlink_to(outside)
        self.git("sap", "warm", "main", fail=True)
        self.git("sap", "cool", fail=True)
        self.assertEqual(list(outside.iterdir()), [outside / "building"])
        pool.unlink()
        outside.rename(pool)
        self.git("sap", "warm", "main", fail=True)
        self.git("sap", "cool", fail=True)
        self.assertEqual((pool / "building").read_text(), "mine")
        self.assertFalse((pool / "owner").exists())

    @unittest.skip(PREWARM_SKIP)
    def test_pool_recovers_after_interrupted_refill(self):
        pool = self.enable_pool()
        # Kill only our detached helper, at its first private Git command.
        self.wrap_git('''case "${GIT_INDEX_FILE-}" in
    */sap-pool-v1/building-*/index) kill -KILL "$PPID"; exit 1 ;;
esac''')
        first = subprocess.run([ROOT / "git-sap", "new", "-d", "../first"], cwd=self.repo,
                               env=self.env, capture_output=True, check=True, timeout=30)
        self.wait_for_workers(first)
        (self.base / "git").unlink()
        self.assertEqual(len(list(pool.glob("building-*"))), 1)
        self.assertFalse(list(pool.glob("slot-*")))
        retry = self.native("-d", "../retry")
        self.wait_for_workers(retry)
        self.assertNotIn(b"prewarmed checkout", retry.stderr)
        self.assertFalse(list(pool.glob("building-*")))
        hit = self.native("-d", "../hit")
        self.wait_for_workers(hit)
        self.assertIn(b"prewarmed checkout", hit.stderr)
        self.assertEqual(contents(self.base / "first"), contents(self.repo))

    @unittest.skip(PREWARM_SKIP)
    def test_pool_keeps_claimed_stage_on_registration_conflict(self):
        pool = self.enable_pool()
        self.wait_for_workers(self.native("-d", "../first"))
        result = self.inject('''if [ "$1" = worktree ] && [ "$2" = add ]; then
    "$REAL_GIT" "$@"
    echo busy > .git/worktrees/wt/index.lock
    exit 0
fi''')
        self.assertIn(b"prewarmed checkout", result.stderr)
        self.assertIn(b"Inspect", result.stderr)
        self.assertNotIn(b"pool worker", result.stderr)
        self.assertFalse(list(pool.glob("slot-*")))
        self.assertFalse((self.base / "wt/keep").exists())
        stage, = self.base.glob(".sap-stage-*")
        self.assertEqual((stage / "claimed/tree/keep").read_bytes(), (self.repo / "keep").read_bytes())

    def test_creation_help_explains_sap_outside_a_repo(self):
        help_text = self.git("sap", "-h", cwd=self.base).stdout
        self.assertIn(b"../<repo>-feature-auth", help_text)
        self.assertIn(b"btrfs", help_text)
        for action in ("new", "add"):
            for flag in ("-h", "--help"):
                result = self.git("sap", action, flag, cwd=self.base)
                self.assertEqual(result.stdout, help_text)
                self.assertFalse(result.stderr)
            missing = self.git("sap", action, cwd=self.base, fail=True)
            self.assertEqual(missing.returncode, 129)
            self.assertFalse(missing.stdout)
            self.assertIn(help_text, missing.stderr)

    def test_reopen_branch_after_removing_worktree(self):
        self.native("-b", "fix/login", "../login")
        target = self.base / "login"
        self.git("commit", "--allow-empty", "-qm", "login work", cwd=target)
        tip = self.git("rev-parse", "HEAD", cwd=target).stdout
        self.git("sap", "remove", "../login")
        retry = self.git("sap", "new", "-b", "fix/login", fail=True)
        self.assertIn(b"git sap new <path> <branch>", retry.stderr)
        self.git("sap", "new", "../login", "fix/login")
        self.assertEqual(self.git("branch", "--show-current", cwd=target).stdout, b"fix/login\n")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=target).stdout, tip)

    def test_colliding_shortcuts_leave_the_second_branch_available(self):
        self.native("-b", "feature/auth")
        first = self.base / "original repo-feature-auth"
        (first / "file").write_text("unfinished\n")
        for disabled in ("0", "1"):
            self.env["SAP_NO_CLONE"] = disabled
            result = self.git("sap", "new", "-b", "feature-auth", fail=True)
            self.assertIn(b"git sap new -b <branch> <path>", result.stderr)
            self.assertEqual((first / "file").read_text(), "unfinished\n")
            self.git("show-ref", "--verify", "--quiet", "refs/heads/feature-auth", fail=True)
        self.env.pop("SAP_NO_CLONE")
        self.native("-b", "feature-auth", "../second")

    def test_shortcut_requires_a_new_folder_even_when_existing_folder_is_empty(self):
        target = self.base / "original repo-demo"
        target.mkdir()
        self.git("sap", "new", "-b", "demo", fail=True)
        self.assertFalse(list(target.iterdir()))
        self.git("sap", "new", "-b", "demo", str(target))
        self.assertEqual(self.git("branch", "--show-current", cwd=target).stdout, b"demo\n")

    def test_shortcut_from_subdir_and_remove_protection(self):
        self.native("-b", "feature/auth", cwd=self.repo / "dir")
        target = self.base / "original repo-feature-auth"
        self.compare(target)
        self.assertEqual(self.git("branch", "--show-current", cwd=target).stdout, b"feature/auth\n")
        self.assertEqual(self.git("sap", "list", "--porcelain", "-z").stdout,
                         self.git("worktree", "list", "--porcelain", "-z").stdout)
        src, dst = self.repo / "keep", target / "keep"
        self.assertFalse(src.samefile(dst))
        assert_shared(self, dst)
        with dst.open("r+b") as output:
            output.write(b"changed")
        shared, total = sharing(dst)
        self.assertLess(shared, total)  # the write copied only the touched extent
        self.assertEqual(src.read_bytes()[:8], b"01234567")
        self.git("sap", "remove", str(target), fail=True)
        self.assertTrue(dst.exists())
        self.git("sap", "remove", "--force", str(target))
        self.assertFalse(target.exists())
        self.git("show-ref", "--verify", "refs/heads/feature/auth")

    def test_staged_unstaged_ignored_deleted_and_unusual_names(self):
        for name in ['"quoted"', "tab\tand\nnewline", "λ", "-", "abc\r", "gone", "empty"]:
            (self.repo / name).write_text("" if name == "empty" else "data")
        self.commit()
        (self.repo / "gone").unlink()
        (self.repo / "cache").mkdir()
        (self.repo / "cache" / "secret").write_text("ignored")
        (self.repo / "file").write_text("two\n")
        self.git("add", "file")
        (self.repo / "file").write_text("bad\n")
        (self.repo / "dir" / "tool").chmod(0o644)
        (self.repo / "untracked").write_text("personal")
        source = contents(self.repo)
        index = (self.repo / ".git/index").read_bytes()
        self.native("--detach", "../wt", "HEAD")
        self.compare(self.base / "wt")
        self.assertEqual(contents(self.repo), source)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)

    def test_nonregular_donors_and_extended_attributes(self):
        (self.repo / "file").unlink()
        os.mkfifo(self.repo / "file")
        (self.repo / "dir").rename(self.base / "outside")
        (self.repo / "dir").symlink_to(self.base / "outside")
        (self.repo / "attrs").write_text("has tags")
        self.git("add", "attrs")
        self.git("commit", "-qm", "tagged")
        os.setxattr(self.repo / "attrs", "user.sap", b"private")
        self.native("../wt")
        self.compare(self.base / "wt")
        self.assertEqual([n for n in os.listxattr(self.base / "wt" / "attrs") if n.startswith("user.")], [])
        self.assertFalse((self.base / "wt" / "dir").is_symlink())

    def test_text_policies_use_committed_attributes(self):
        (self.repo / ".gitattributes").write_text("* text=auto eol=lf\n*.windows text eol=crlf\n")
        (self.repo / "other.windows").write_bytes(b"hello\n")
        self.commit()
        (self.repo / "file").write_bytes(b"one\r\n")
        (self.repo / ".gitattributes").write_text("* -text\n")
        self.native("-d", "../wt")
        self.compare(self.base / "wt")
        self.assertEqual((self.base / "wt/file").read_bytes(), b"one\n")
        self.assertEqual((self.base / "wt/other.windows").read_bytes(), b"hello\r\n")

    def test_linked_source_and_sha256_index(self):
        self.repo = self.base / "sha256"
        self.repo.mkdir()
        self.git("init", "--object-format=sha256", "-q", "-b", "main")
        self.seed()
        (self.repo / "large").write_bytes(b"0123456789" * 100003)
        self.commit()
        self.native("../link1", "HEAD")
        assert_shared(self, self.base / "link1/large")
        self.native("-b", "linked", "../link2", cwd=self.base / "link1")
        self.compare(self.base / "link2")
        self.git("fsck", "--no-dangling", cwd=self.base / "link2")

    def test_lf_text_fast_path_keeps_git_conversions_and_detects_edits(self):
        (self.repo / ".gitattributes").write_text(
            "* text=auto eol=lf\n*.id ident\n*.win text eol=crlf\n"
        )
        (self.repo / "lf").write_bytes(b"hello\n" * 50000)
        (self.repo / "binary").write_bytes(b"\x00\r\nsample")
        (self.repo / "source.id").write_bytes(b"$Id$\n")
        (self.repo / "script.win").write_bytes(b"echo hello\n")
        self.commit()
        (self.repo / "file").write_bytes(b"two\n")
        target = self.base / "wt"
        self.native("-d", "../wt")
        self.compare(target)
        self.assertEqual((target / "file").read_bytes(), b"one\n")
        self.assertEqual((target / "script.win").read_bytes(), b"echo hello\r\n")
        self.assertIn(b"$Id: ", (target / "source.id").read_bytes())
        assert_shared(self, target / "lf")
        (target / "lf").write_bytes(b"world\n" * 50000)
        self.assertIn(b" M lf", self.git("status", "--porcelain", cwd=target).stdout)

    def test_raw_match_with_unnormalized_crlf_still_gets_git_refresh(self):
        data = b"alpha\r\nbeta\r\n"
        (self.repo / "stored").write_bytes(data)
        self.commit()
        # Add the rule without renormalizing the existing blob. A raw match
        # alone would incorrectly mark this file clean in the staged index.
        (self.repo / ".gitattributes").write_text("stored text eol=lf\n")
        self.git("add", ".gitattributes")
        self.git("commit", "-qm", "enable LF without renormalizing")
        result = self.git("sap", "new", "--detach", "../wt")
        self.assertIn(b"git worktree add", result.stderr)
        self.assertEqual((self.base / "wt/stored").read_bytes(), data)
        self.assertFalse(list((self.repo / ".git").glob("sap-stage-*")))

    def test_existing_destinations_never_get_overwritten(self):
        dst = self.base / "occupied"
        dst.mkdir()
        (dst / "keep").write_text("mine")
        self.git("sap", "new", "-d", str(dst), fail=True)
        link = self.base / "dangling"
        link.symlink_to("missing")
        for path in (dst, dst / "keep", link):
            self.git("sap", "add", "-b", "retry", str(path), "HEAD", fail=True)
            self.git("show-ref", "--verify", "--quiet", "refs/heads/retry", fail=True)
        self.assertEqual((dst / "keep").read_text(), "mine")
        self.git("sap", "new", "-b", "main", "../invalid", fail=True)
        self.assertFalse((self.base / "invalid").exists())
        self.assertFalse(list((self.repo / ".git").glob("sap-stage-*")))

    def test_other_commits_hooks_filters_and_sparse_checkout_delegate(self):
        (self.repo / "later").write_text("later")
        self.commit()
        result = self.git("sap", "new", "--detach", "../old", "HEAD~1")
        self.assertIn(b"reflink:", result.stderr)
        self.assertFalse((self.base / "old/later").exists())
        self.assertEqual(
            self.git("rev-parse", "HEAD", cwd=self.base / "old").stdout,
            self.git("rev-parse", "HEAD~1").stdout,
        )
        hook = self.repo / ".git/hooks/post-checkout"
        hook.write_text('#!/bin/sh\nprintf "%s" "$3" >> hook-ran\n')
        hook.chmod(0o755)
        self.git("sap", "new", "-d", "../hooked")
        self.assertEqual((self.base / "hooked/hook-ran").read_text(), "1")
        hook.unlink()
        (self.repo / ".gitattributes").write_text("file filter=passthrough\n")
        self.commit()
        self.assertIn(b"checkout filter", self.git("sap", "new", "-d", "../filtered").stderr)
        self.git("sparse-checkout", "set", "dir")
        self.assertIn(b"git worktree add", self.git("sap", "new", "-d", "../sparse").stderr)

    def test_non_utf8_argument_cannot_remove_a_different_checkout(self):
        self.native("-d", "../odd-\ufffd")
        result = self.git("sap", "remove", "--force", b"../odd-\xff", fail=True)
        self.assertIn(b"UTF-8", result.stderr)
        self.assertTrue((self.base / "odd-\ufffd/keep").exists())

    def test_many_files_relative_registration_and_same_size_change(self):
        self.git("config", "worktree.useRelativePaths", "true")
        for i in range(120):
            (self.repo / "dir" / f"data-{i}").write_bytes(bytes([i]) * 5000)
        self.commit()
        self.native("-d", "../wt")
        dst = self.base / "wt"
        self.compare(dst)
        (dst / "dir/data-52").write_bytes(b"X" * 5000)
        self.assertIn(b" M dir/data-52", self.git("status", "--porcelain", cwd=dst).stdout)
        self.assertEqual((self.repo / "dir/data-52").read_bytes(), bytes([52]) * 5000)

    def test_nested_directories_and_restrictive_umask(self):
        for i in range(120):
            folder = self.repo / "dir" / f"part-{i % 5}" / "more" / f"d-{i // 5}"
            folder.mkdir(parents=True)
            (folder / "test").write_bytes(b"0123456789" * 2048)
        self.commit()
        result = subprocess.run(
            ["git", "sap", "new", "-d", "../wt"], cwd=self.repo, env=self.env,
            umask=0o077, capture_output=True, check=True, timeout=30
        )
        self.assertIn(b"reflink: ", result.stderr)
        dst = self.base / "wt"
        self.compare(dst)
        self.assertEqual((dst / "dir/tool").stat().st_mode & 0o777, 0o700)
        self.assertEqual((dst / "keep").stat().st_mode & 0o777, 0o600)
        assert_shared(self, dst / "keep")

    def test_single_worker_file_path_and_timings(self):
        self.env.update(SAP_PROFILE="1", BLOOD_THREADS="1")
        for i in range(20):
            (self.repo / "dir" / str(i)).write_bytes(bytes([i]) * 8192)
        self.commit()
        result = self.native("-d", "../wt")
        self.assertIn(b"sap: time ", result.stderr)
        self.compare(self.base / "wt")

    def test_explicit_opt_out_uses_git(self):
        self.env["SAP_NO_CLONE"] = "1"
        result = self.git("sap", "new", "-d", "../wt")
        self.assertIn(b"git worktree add", result.stderr)
        self.compare(self.base / "wt")

    def test_warm_is_refused_on_linux_and_leaves_no_state(self):
        config = self.repo / ".git/config"
        original = config.read_bytes()
        refused = self.git("sap", "warm", "main", fail=True)
        self.assertIn(PREWARM_SKIP.encode(), refused.stderr)
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse((self.repo / ".git/sap-pool-v1").exists())
        self.git("sap", "cool")
        self.assertEqual(config.read_bytes(), original)

    def test_donor_under_symlinked_ancestor_is_not_cloned(self):
        outside = self.base / "outside"
        (self.repo / "dir").rename(outside)
        (self.repo / "dir").symlink_to(outside)
        self.native("-d", "../wt")
        target = self.base / "wt"
        self.assertFalse((target / "dir").is_symlink())
        self.compare(target)
        assert_unshared(self, target / "dir/tool")
        assert_shared(self, target / "keep")

    def test_clones_keep_the_donor_modification_time(self):
        self.native("-d", "../wt")
        target = self.base / "wt"
        self.assertEqual(os.stat(target / "keep").st_mtime_ns, os.stat(self.repo / "keep").st_mtime_ns)

    def test_status_is_clean_after_new_without_rehashing(self):
        self.native("-d", "../wt")
        target = self.base / "wt"
        index = Path(target, self.git("rev-parse", "--git-path", "index", cwd=target).stdout.decode().strip())
        debug = self.git("ls-files", "--debug", "--", "keep", cwd=target).stdout.decode().splitlines()
        mtime = next(line.split(":", 1)[1].strip() for line in debug if line.strip().startswith("mtime:"))
        seconds, nanoseconds = map(int, mtime.split(":"))
        entry = seconds * 10**9 + nanoseconds
        self.assertEqual(entry, os.stat(target / "keep").st_mtime_ns)
        # Git rereads an entry that is not older than the index (racily clean).
        self.assertLess(entry, os.stat(index).st_mtime_ns)
        self.assertFalse(self.git("status", "--porcelain", cwd=target).stdout)

    def test_git_written_files_are_not_shared_and_match_head(self):
        (self.repo / "large").write_bytes(b"A" * 262144)
        (self.repo / "gone-big").write_bytes(b"G" * 262144)
        self.commit()
        (self.repo / "large").write_bytes(b"B" * 262144)  # dirty: the donor no longer matches the index
        (self.repo / "gone-big").unlink()  # deleted: Git must recreate it
        self.native("-d", "../wt")
        target = self.base / "wt"
        self.compare(target)
        self.assertEqual((target / "large").read_bytes(), b"A" * 262144)
        self.assertEqual((target / "gone-big").read_bytes(), b"G" * 262144)
        assert_unshared(self, target / "large")
        assert_unshared(self, target / "gone-big")
        self.assertEqual(os.readlink(target / "link"), "file")
        assert_shared(self, target / "keep")

    def test_destination_on_another_btrfs_subvolume_shares_extents(self):
        nosnap = Path.home() / ".nosnap"
        if not os.access(nosnap, os.W_OK):
            self.skipTest("no writable ~/.nosnap directory")
        if os.stat(nosnap).st_dev == os.stat(self.base).st_dev or filesystem(nosnap) != "btrfs":
            self.skipTest("~/.nosnap is not a separate btrfs subvolume from the test area")
        scratch = Path(tempfile.mkdtemp(prefix="sap-test.", dir=nosnap))
        self.addCleanup(shutil.rmtree, scratch, True)
        target = scratch / "wt"
        self.native("-d", str(target))
        self.compare(target)
        assert_shared(self, target / "keep")

    def test_non_reflink_filesystem_falls_back_to_git(self):
        if not os.access("/dev/shm", os.W_OK):
            self.skipTest("no writable /dev/shm")
        if filesystem("/dev/shm") != "tmpfs":
            self.skipTest("/dev/shm is not tmpfs")
        scratch = Path(tempfile.mkdtemp(prefix="sap-test.", dir="/dev/shm"))
        self.addCleanup(shutil.rmtree, scratch, True)
        target = scratch / "wt"
        result = self.git("sap", "new", "--detach", str(target))
        self.assertIn(b"git worktree add", result.stderr)
        self.assertEqual(sorted(p.name for p in scratch.iterdir()), ["wt"])
        self.assertEqual(list((self.repo / ".git").glob("sap-stage-*")), [])
        self.compare(target)
    def wrap_git(self, script):
        real_git = shutil.which("git", path=self.env["PATH"])
        wrapper = self.base / "git"
        wrapper.write_text("#!/bin/sh\nset -eu\n" + script + '\nexec "$REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        self.env.update(PATH=f"{self.base}:{self.env['PATH']}", REAL_GIT=real_git)

    def inject(self, script):
        self.wrap_git(script)
        result = subprocess.run([ROOT / "git-sap", "new", "-d", "../wt"], cwd=self.repo,
                                env=self.env, capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        return result

    def test_interrupt_before_registration_removes_staging(self):
        result = self.inject('case " $* " in *" read-tree "*) kill -TERM "$PPID" ;; esac')
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertFalse((self.base / "wt").exists())
        self.assertFalse(list((self.repo / ".git").glob("sap-stage-*")))

    def test_foreign_file_after_registration_survives(self):
        result = self.inject('''if [ "$1" = worktree ] && [ "$2" = add ]; then
    "$REAL_GIT" "$@"
    echo mine > ../wt/keep
    exit 0
fi''')
        self.assertIn(b"Inspect", result.stderr)
        self.assertEqual((self.base / "wt/keep").read_text(), "mine\n")
        stage, = self.base.glob(".sap-stage-*")
        self.assertEqual((stage / "tree/keep").read_bytes(), (self.repo / "keep").read_bytes())

    def test_existing_index_lock_blocks_installation(self):
        result = self.inject('''if [ "$1" = worktree ] && [ "$2" = add ]; then
    "$REAL_GIT" "$@"
    echo busy > .git/worktrees/wt/index.lock
    exit 0
fi''')
        self.assertIn(b"Inspect", result.stderr)
        self.assertEqual((self.repo / ".git/worktrees/wt/index.lock").read_text(), "busy\n")
        self.assertFalse((self.base / "wt/keep").exists())

    def test_head_movement_does_not_install_wrong_commit(self):
        (self.repo / "later").write_text("only on HEAD")
        self.commit()
        result = self.inject('''if [ "$1" = worktree ] && [ "$2" = add ]; then
    "$REAL_GIT" "$@"
    "$REAL_GIT" -C ../wt update-ref HEAD HEAD~1
    exit 0
fi''')
        self.assertIn(b"HEAD changed", result.stderr)
        self.assertFalse((self.base / "wt/later").exists())
        self.assertFalse((self.repo / ".git/worktrees/wt/index").exists())
        stage, = self.base.glob(".sap-stage-*")
        self.assertTrue((stage / "tree/later").exists())


if __name__ == "__main__":
    unittest.main()
