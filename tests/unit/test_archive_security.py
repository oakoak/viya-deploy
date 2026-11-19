"""Регрессии на A2 (REVIEW.md): безопасная распаковка архива и точный путь BUILD_INFO.

Архивы собираются вручную через tarfile, чтобы подложить то, чего write_archive никогда не пишет:
симлинки, хардлинки, device/fifo, абсолютные пути, `..`, setuid-биты, чужой владелец.
"""
import io
import os
import stat
import tarfile

import pytest

from amldeploy import archive
from amldeploy.version import FORMAT_VERSION

GOOD_INFO = f"BUILD_NAME=b1\nFORMAT_VERSION={FORMAT_VERSION}\n"


def _file(name, data=b"x", mode=0o644, **attrs):
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = mode
    for k, v in attrs.items():
        setattr(ti, k, v)
    return ti, data


def _dir(name, mode=0o755, **attrs):
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.DIRTYPE
    ti.mode = mode
    for k, v in attrs.items():
        setattr(ti, k, v)
    return ti, None


def _special(name, typ, linkname=""):
    ti = tarfile.TarInfo(name)
    ti.type = typ
    ti.linkname = linkname
    return ti, None


def _make_tar(path, entries):
    with tarfile.open(str(path), "w:gz") as tar:
        for ti, data in entries:
            tar.addfile(ti, io.BytesIO(data) if data is not None else None)
    return str(path)


def _good_entries():
    return [
        _dir("b1"),
        _file("b1/env/COR/a.sas", b"proc print; run;\n"),
        _file("b1/BUILD_INFO", GOOD_INFO.encode()),
    ]


def _listing(root):
    out = []
    for r, dirs, files in os.walk(str(root)):
        for n in dirs + files:
            out.append(os.path.relpath(os.path.join(r, n), str(root)))
    return sorted(out)


# --- типы элементов: только обычные файлы и каталоги -------------------------------------------

@pytest.mark.parametrize("bad", [
    _special("b1/link", tarfile.SYMTYPE, "env"),               # симлинк внутрь сборки — тоже отказ
    _special("b1/evil", tarfile.SYMTYPE, "/etc/passwd"),
    _special("b1/hard", tarfile.LNKTYPE, "b1/env/COR/a.sas"),
    _special("b1/chr", tarfile.CHRTYPE),
    _special("b1/blk", tarfile.BLKTYPE),
    _special("b1/fifo", tarfile.FIFOTYPE),
], ids=["symlink-inside", "symlink-abs", "hardlink", "chardev", "blockdev", "fifo"])
def test_extract_rejects_non_regular_members_before_writing(tmp_path, bad):
    # опасный элемент — ПОСЛЕДНИМ: проверка обязана пройти до записи чего-либо на диск
    arc = _make_tar(tmp_path / "a.tar.gz", _good_entries() + [bad])
    dest = tmp_path / "dest"
    with pytest.raises(RuntimeError):
        archive.extract_archive(arc, str(dest))
    assert _listing(dest) == []


@pytest.mark.parametrize("bad", [
    _special("b1/link", tarfile.SYMTYPE, "env"),
    _special("b1/hard", tarfile.LNKTYPE, "b1/BUILD_INFO"),
    _special("b1/fifo", tarfile.FIFOTYPE),
], ids=["symlink", "hardlink", "fifo"])
def test_read_build_info_rejects_unsafe_archive(tmp_path, bad):
    arc = _make_tar(tmp_path / "a.tar.gz", _good_entries() + [bad])
    with pytest.raises(RuntimeError):
        archive.read_build_info_from_archive(arc)


# --- пути ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "/etc/evil",
    "/b1/evil",
    "../evil",
    "b1/../../evil",
    "b1/../evil",       # остаётся внутри dest, но выходит из верхнего каталога — тоже отказ
    "b1/env/../../b2/x",
], ids=["abs", "abs-top", "dotdot-top", "dotdot-escape", "dotdot-sibling", "dotdot-nested"])
def test_extract_rejects_absolute_and_dotdot(tmp_path, name):
    arc = _make_tar(tmp_path / "a.tar.gz", _good_entries() + [_file(name)])
    dest = tmp_path / "dest"
    with pytest.raises(RuntimeError):
        archive.extract_archive(arc, str(dest))
    assert _listing(dest) == []
    assert not (tmp_path / "evil").exists()


def test_extract_rejects_multiple_top_dirs(tmp_path):
    arc = _make_tar(tmp_path / "a.tar.gz", _good_entries() + [_file("b2/x")])
    dest = tmp_path / "dest"
    with pytest.raises(RuntimeError):
        archive.extract_archive(arc, str(dest))
    assert _listing(dest) == []


def test_extract_rejects_file_at_top_level(tmp_path):
    arc = _make_tar(tmp_path / "a.tar.gz", [_file("b1", b"not a dir")])
    with pytest.raises(RuntimeError):
        archive.extract_archive(arc, str(tmp_path / "dest"))


def test_extract_rejects_empty_archive(tmp_path):
    arc = _make_tar(tmp_path / "a.tar.gz", [])
    with pytest.raises(RuntimeError):
        archive.extract_archive(arc, str(tmp_path / "dest"))


# --- права и владелец ---------------------------------------------------------------------------

def test_extract_strips_special_bits_and_normalizes_modes(tmp_path):
    entries = [
        _dir("b1", mode=0o1777),
        _dir("b1/env", mode=0o2777),
        _file("b1/env/run.sh", b"#!/bin/sh\n", mode=0o4777),
        _file("b1/env/data.sas", b"x", mode=0o6666),
        _file("b1/BUILD_INFO", GOOD_INFO.encode(), mode=0o600),
    ]
    arc = _make_tar(tmp_path / "a.tar.gz", entries)
    dest = tmp_path / "dest"
    archive.extract_archive(arc, str(dest))

    def mode(p):
        return stat.S_IMODE(os.stat(str(dest / p)).st_mode)

    for p in ["b1", "b1/env", "b1/env/run.sh", "b1/env/data.sas", "b1/BUILD_INFO"]:
        m = mode(p)
        assert m & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX) == 0, (p, oct(m))
        assert m & 0o022 == 0, (p, oct(m))  # ни group-, ни other-write
    assert mode("b1/env/run.sh") == 0o755
    assert mode("b1/env/data.sas") == 0o644
    assert mode("b1/BUILD_INFO") == 0o644  # читаемо, а не 0600 из архива
    assert mode("b1") == 0o755
    assert mode("b1/env") == 0o755


def test_extract_resets_owner(tmp_path, monkeypatch):
    """Владелец из архива не переносится: в chown уходят uid/gid текущего процесса и пустые имена
    (иначе под root tarfile сделал бы chown на uname/uid из архива)."""
    seen = []
    orig_chown = tarfile.TarFile.chown

    def spy(self, tarinfo, targetpath, numeric_owner):
        seen.append((tarinfo.name, tarinfo.uid, tarinfo.gid, tarinfo.uname, tarinfo.gname))
        return orig_chown(self, tarinfo, targetpath, numeric_owner)

    monkeypatch.setattr(tarfile.TarFile, "chown", spy)
    owner = dict(uid=0, gid=0, uname="root", gname="root")
    entries = [
        _dir("b1", **owner),
        _file("b1/env/a.sas", b"x", **owner),
        _file("b1/BUILD_INFO", GOOD_INFO.encode(), uid=12345, gid=54321, uname="evil", gname="evil"),
    ]
    arc = _make_tar(tmp_path / "a.tar.gz", entries)
    archive.extract_archive(arc, str(tmp_path / "dest"))

    assert seen, "chown не вызывался — тест не проверяет то, что должен"
    me = (os.getuid(), os.getgid())
    for name, uid, gid, uname, gname in seen:
        assert uname in ("", None) and gname in ("", None), name
        assert uid in (me[0], None) and gid in (me[1], None), name


# --- BUILD_INFO по точному пути ----------------------------------------------------------------

def test_read_build_info_uses_exact_top_level_path(tmp_path):
    entries = [
        _dir("b1"),
        # ложный BUILD_INFO в подкаталоге, лежит в архиве РАНЬШЕ настоящего
        _file("b1/env/BUILD_INFO", b"BUILD_NAME=fake\nFORMAT_VERSION=999\n"),
        _file("b1/BUILD_INFO", GOOD_INFO.encode()),
    ]
    arc = _make_tar(tmp_path / "a.tar.gz", entries)
    top, info = archive.read_build_info_from_archive(arc)
    assert top == "b1"
    assert info["BUILD_NAME"] == "b1"
    assert info["FORMAT_VERSION"] == str(FORMAT_VERSION)


def test_read_build_info_ignores_nested_only(tmp_path):
    entries = [_dir("b1"), _file("b1/env/BUILD_INFO", GOOD_INFO.encode())]
    arc = _make_tar(tmp_path / "a.tar.gz", entries)
    with pytest.raises(RuntimeError):
        archive.read_build_info_from_archive(arc)


def test_read_build_info_rejects_build_info_as_directory(tmp_path):
    entries = [_dir("b1"), _dir("b1/BUILD_INFO")]
    arc = _make_tar(tmp_path / "a.tar.gz", entries)
    with pytest.raises(RuntimeError):
        archive.read_build_info_from_archive(arc)


# --- нормальный архив по-прежнему работает -----------------------------------------------------

def test_dot_slash_prefix_is_accepted(tmp_path):
    entries = [_dir("./b1"), _file("./b1/env/a.sas"), _file("./b1/BUILD_INFO", GOOD_INFO.encode())]
    arc = _make_tar(tmp_path / "a.tar.gz", entries)
    top, info = archive.read_build_info_from_archive(arc)
    assert top == "b1"
    dest = tmp_path / "dest"
    archive.extract_archive(arc, str(dest))
    assert (dest / "b1" / "env" / "a.sas").is_file()


def test_write_archive_output_passes_validation(tmp_path):
    content = tmp_path / "content"
    (content / "env" / "COR").mkdir(parents=True)
    (content / "env" / "COR" / "a.sas").write_text("x", encoding="utf-8")
    (content / "jobs").mkdir()
    (content / "jobs" / "config.yaml").write_text("version: 1\n", encoding="utf-8")
    arc = archive.write_archive(str(tmp_path / "build-b1.tar.gz"), "b1", str(content), GOOD_INFO)
    dest = tmp_path / "dest"
    archive.extract_archive(arc, str(dest))
    assert _listing(dest) == sorted([
        "b1", "b1/BUILD_INFO", "b1/env", "b1/env/COR", "b1/env/COR/a.sas", "b1/jobs", "b1/jobs/config.yaml",
    ])


def test_extract_rejects_file_dir_conflict_before_writing(tmp_path):
    arc = _make_tar(tmp_path / "a.tar.gz", _good_entries() + [_file("b1/env/COR/a.sas/x")])
    dest = tmp_path / "dest"
    with pytest.raises(RuntimeError):
        archive.extract_archive(arc, str(dest))
    assert _listing(dest) == []


@pytest.mark.parametrize("kind", ["file", "dir"])
def test_write_archive_rejects_symlink_in_content(tmp_path, kind):
    # write_archive не должен молча класть в архив содержимое по симлинку (или пропускать
    # симлинк на каталог): extract_archive всё равно отклонит такой архив на сервере
    content = tmp_path / "content"
    (content / "env").mkdir(parents=True)
    (content / "env" / "a.sas").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s", encoding="utf-8")
    target = str(outside / "secret.txt") if kind == "file" else str(outside)
    os.symlink(target, str(content / "env" / "link"))
    out = tmp_path / "dist" / "build-b1.tar.gz"

    with pytest.raises(RuntimeError) as ei:
        archive.write_archive(str(out), "b1", str(content), GOOD_INFO)
    msg = str(ei.value)
    assert "env/link" in msg and "имлинк" in msg
    assert not out.exists()  # проверка до записи: битый/частичный архив не остаётся
