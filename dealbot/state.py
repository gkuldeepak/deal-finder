"""Persistent state handling.

The SQLite database lives compressed in the state directory (``deals.db.gz``) which the workflow checks out
from / commits to a dedicated ``state`` branch. A previous good copy is kept as ``deals.db.gz.bak`` so a
corrupted file can always be recovered. The working copy is decompressed into ``<state>/.work``.
"""
from __future__ import annotations

import gzip
import logging
import os
import shutil
import sqlite3
from pathlib import Path

log = logging.getLogger(__name__)

DB_GZ = "deals.db.gz"
DB_BAK = "deals.db.gz.bak"


def _check(path: Path) -> bool:
    try:
        con = sqlite3.connect(str(path))
        ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        con.close()
        return ok
    except sqlite3.DatabaseError:
        return False


def work_path(state_dir: Path, db_file: str) -> Path:
    return state_dir / ".work" / db_file


def restore(state_dir: Path, db_file: str) -> tuple[Path, str]:
    """Decompress the persisted DB into the working location. Returns (path, how)."""
    work = work_path(state_dir, db_file)
    work.parent.mkdir(parents=True, exist_ok=True)
    for name, how in ((DB_GZ, "restored"), (DB_BAK, "restored_from_backup")):
        src = state_dir / name
        if not src.exists():
            continue
        tmp = work.with_suffix(".restore")
        try:
            with gzip.open(src, "rb") as fi, open(tmp, "wb") as fo:
                shutil.copyfileobj(fi, fo)
        except (OSError, EOFError) as e:
            log.error("state file %s unreadable: %s", name, e)
            tmp.unlink(missing_ok=True)
            continue
        if _check(tmp):
            os.replace(tmp, work)
            if how != "restored":
                log.warning("primary state was corrupt; recovered from backup")
            return work, how
        log.error("state file %s failed integrity check", name)
        tmp.unlink(missing_ok=True)
    if (state_dir / DB_GZ).exists() or (state_dir / DB_BAK).exists():
        # never silently overwrite unreadable history: keep it aside for manual inspection
        for name in (DB_GZ, DB_BAK):
            p = state_dir / name
            if p.exists():
                shutil.copy2(p, state_dir / f"{name}.corrupt")
        how = "fresh_after_corruption"
    else:
        how = "fresh"
    work.unlink(missing_ok=True)
    return work, how


def save(work: Path, state_dir: Path) -> int:
    """Consistent snapshot (SQLite backup API) -> gzip -> verify -> atomic replace, keeping one backup."""
    state_dir.mkdir(parents=True, exist_ok=True)
    snap = work.with_suffix(".snapshot")
    snap.unlink(missing_ok=True)
    src = sqlite3.connect(str(work))
    dst = sqlite3.connect(str(snap))
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    if not _check(snap):
        snap.unlink(missing_ok=True)
        raise RuntimeError("snapshot failed integrity check; state not saved")
    tmp_gz = state_dir / (DB_GZ + ".tmp")
    with open(snap, "rb") as fi, gzip.open(tmp_gz, "wb", compresslevel=9) as fo:
        shutil.copyfileobj(fi, fo)
    snap.unlink(missing_ok=True)
    with gzip.open(tmp_gz, "rb") as fi:  # verify the archive decompresses fully
        while fi.read(1 << 20):
            pass
    cur = state_dir / DB_GZ
    if cur.exists():
        os.replace(cur, state_dir / DB_BAK)
    os.replace(tmp_gz, cur)
    return cur.stat().st_size
