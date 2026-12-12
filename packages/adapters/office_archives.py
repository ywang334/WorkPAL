"""Bounded ZIP/RAR readers; archive paths are metadata, never output paths."""

import ctypes as ct
import ctypes.util
import os
import re
import struct
import zlib
import stat
import zipfile
from pathlib import Path, PurePosixPath

from packages.adapters.office_limits import file_bytes

from packages.workpal import ROOT, configuration

MAX_ENTRIES = configuration()["office_limits"]["archive_entries"]
MAX_FILES = configuration()["office_limits"]["archive_files"]
MAX_TOTAL_BYTES = configuration()["office_limits"]["expanded_bytes"]
CHUNK_SIZE = 65536


def member_path(name):
    name = name.replace("\\", "/")
    if (not name or name.startswith("/") or ":" in name
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
            or ".." in name.split("/") or len(name) > configuration()["office_limits"]["archive_path_chars"]):
        raise ValueError("压缩包包含不安全的文件路径，未解压任何文件。")
    parts = PurePosixPath(name).parts
    if not parts:
        raise ValueError("压缩包包含无效文件名。")
    return "/".join(parts)


class ArchiveOutput:
    def __init__(self, output):
        self.output = output
        self.artifacts = []
        self.members = []
        self.names = set()
        self.total = 0
        self.entries = 0
        self.file_limit = file_bytes()

    def check(self, name):
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise ValueError(f"压缩包超过 {MAX_ENTRIES} 个目录或文件条目，请拆分后重试。")
        return member_path(name)

    def write(self, source_path, declared_size, chunks):
        if len(self.artifacts) >= MAX_FILES:
            raise ValueError(f"一次最多解压 {MAX_FILES} 个文件，请拆分压缩包。")
        if declared_size < 0 or declared_size > self.file_limit:
            raise ValueError(f"解压后的单个文件不能超过 {self.file_limit // 1024 // 1024} MiB。")
        if self.total + declared_size > MAX_TOTAL_BYTES:
            raise ValueError(f"解压后总大小超过 {MAX_TOTAL_BYTES // 1048576} MiB。")
        original = re.sub(r'[<>"|?*]', "_", PurePosixPath(source_path).name).strip(" .")
        if not original:
            raise ValueError("压缩包包含无效文件名。")
        suffix = Path(original).suffix
        stem = original[:-len(suffix)] if suffix else original
        name, count = stem + suffix, 1
        while name.casefold() in self.names:
            count += 1
            name = f"{stem} ({count}){suffix}"
        self.names.add(name.casefold())
        # A generated path prevents both traversal and duplicate-name overwrites.
        path = self.output / f"member-{len(self.artifacts):04d}"
        size = 0
        with path.open("xb") as stream:
            for chunk in chunks:
                size += len(chunk)
                self.total += len(chunk)
                if size > self.file_limit or self.total > MAX_TOTAL_BYTES:
                    raise ValueError("实际解压大小超过限制，请拆分压缩包。")
                stream.write(chunk)
        if size != declared_size:
            raise ValueError("压缩包中的文件长度不完整或与目录不一致。")
        self.artifacts.append({"path": str(path), "name": name})
        self.members.append({"source_path": source_path, "name": name, "size": size})


def zip_name(entry, encoding):
    name = entry.orig_filename
    if "\0" in name:
        raise ValueError("压缩包包含不安全的文件路径。")
    if entry.flag_bits & 0x800:
        return name
    raw = name.encode("cp437")
    extra = entry.extra
    while len(extra) >= 4:
        tag, size = struct.unpack_from("<HH", extra)
        field, extra = extra[4:4 + size], extra[4 + size:]
        if (tag == 0x7075 and len(field) > 5 and field[0] == 1
                and int.from_bytes(field[1:5], "little") == zlib.crc32(raw)):
            return field[5:].decode("utf-8")
    candidates = ("utf-8", configuration()["archives"]["legacy_encoding"], "cp437") if encoding == "auto" else (encoding,)
    for candidate in candidates:
        try:
            return raw.decode(candidate)
        except UnicodeDecodeError:
            continue
    raise ValueError("无法按所选编码读取文件名，请调整文件名编码。")


def unzip(path, target, encoding):
    try:
        with zipfile.ZipFile(path) as archive:
            if len(archive.infolist()) > MAX_ENTRIES:
                raise ValueError(f"压缩包超过 {MAX_ENTRIES} 个条目，请拆分后重试。")
            for entry in archive.infolist():
                source = target.check(zip_name(entry, encoding))
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError("暂不支持解压符号链接、设备文件等特殊条目。")
                if entry.flag_bits & 1:
                    raise ValueError("暂不支持加密压缩包，请先去除密码后重新上传。")
                if entry.is_dir():
                    continue
                with archive.open(entry) as stream:
                    target.write(source, entry.file_size, iter(lambda: stream.read(CHUNK_SIZE), b""))
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        raise ValueError("ZIP 已损坏、使用了不支持的压缩方法或需要密码，请重新打包后上传。") from exc


def rar_library():
    """Bind only the streaming reader API; no filesystem extraction API is used."""
    bundled = ROOT / "runtime/libarchive/libarchive.so.13"
    library = str(bundled) if bundled.is_file() else ctypes.util.find_library("archive")
    if not library:
        raise ImportError("RAR requires libarchive")
    lib = ct.CDLL(library)
    pointer, integer = ct.c_void_p, ct.c_int
    signatures = {
        "archive_read_new": (pointer, []),
        "archive_read_support_format_rar": (integer, [pointer]),
        "archive_read_support_format_rar5": (integer, [pointer]),
        "archive_read_set_format_option": (integer, [pointer, ct.c_char_p, ct.c_char_p, ct.c_char_p]),
        "archive_read_open_filename": (integer, [pointer, ct.c_char_p, ct.c_size_t]),
        "archive_read_next_header": (integer, [pointer, ct.POINTER(pointer)]),
        "archive_read_data": (ct.c_ssize_t, [pointer, pointer, ct.c_size_t]),
        "archive_read_free": (integer, [pointer]),
        "archive_error_string": (ct.c_char_p, [pointer]),
        "archive_entry_pathname_utf8": (ct.c_char_p, [pointer]),
        "archive_entry_size": (ct.c_int64, [pointer]),
        "archive_entry_filetype": (ct.c_uint, [pointer]),
        "archive_entry_symlink": (ct.c_char_p, [pointer]),
        "archive_entry_hardlink": (ct.c_char_p, [pointer]),
        "archive_entry_is_encrypted": (integer, [pointer]),
    }
    try:
        for name, (result, args) in signatures.items():
            function = getattr(lib, name)
            function.restype, function.argtypes = result, args
    except AttributeError as exc:
        raise ImportError("RAR requires libarchive with RAR5 support") from exc
    return lib


def unrar(path, target, encoding):
    lib = rar_library()
    archive = lib.archive_read_new()
    if not archive:
        raise MemoryError("Cannot allocate archive reader")

    def check(code):
        if code < 0:
            detail = (lib.archive_error_string(archive) or b"").decode("utf-8", "replace").lower()
            if any(word in detail for word in ("encrypt", "passphrase", "password")):
                raise ValueError("暂不支持加密压缩包，请先去除密码后重新上传。")
            raise ValueError("RAR 已损坏、缺少分卷或使用了不支持的格式，请提供完整的非加密单卷包。")
        return code

    try:
        check(lib.archive_read_support_format_rar(archive))
        check(lib.archive_read_support_format_rar5(archive))
        charset = configuration()["archives"]["legacy_encoding"] if encoding == "auto" else encoding
        check(lib.archive_read_set_format_option(archive, b"rar", b"hdrcharset", charset.encode("ascii")))
        check(lib.archive_read_open_filename(archive, os.fsencode(path), CHUNK_SIZE))
        entry, buffer = ct.c_void_p(), ct.create_string_buffer(CHUNK_SIZE)
        while True:
            status = check(lib.archive_read_next_header(archive, ct.byref(entry)))
            if status == 1:  # ARCHIVE_EOF
                break
            raw_name = lib.archive_entry_pathname_utf8(entry)
            if not raw_name:
                raise ValueError("RAR 文件名无法解码，请使用 Unicode 文件名重新打包。")
            source = target.check(raw_name.decode("utf-8"))
            kind = lib.archive_entry_filetype(entry)
            if (lib.archive_entry_symlink(entry) or lib.archive_entry_hardlink(entry)
                    or kind not in (stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError("暂不支持解压符号链接、硬链接或特殊条目。")
            if lib.archive_entry_is_encrypted(entry):
                raise ValueError("暂不支持加密压缩包，请先去除密码后重新上传。")
            if kind == stat.S_IFDIR:
                continue

            def chunks():
                while True:
                    size = check(lib.archive_read_data(archive, buffer, CHUNK_SIZE))
                    if not size:
                        break
                    yield buffer.raw[:size]

            target.write(source, lib.archive_entry_size(entry), chunks())
    finally:
        lib.archive_read_free(archive)


def extract_archive(path, output, encoding="auto"):
    path = Path(path)
    target = ArchiveOutput(output)
    if path.suffix.lower() == ".zip":
        unzip(path, target, encoding)
    elif path.suffix.lower() == ".rar":
        unrar(path, target, encoding)
    else:
        raise ValueError("解压工具只接受 ZIP 或 RAR 文件。")
    return {
        "text": f"已解压 {len(target.artifacts)} 个文件。同名文件已自动编号，可下载或继续读取。",
        "members": target.members, "file_count": len(target.artifacts), "total_bytes": target.total,
        "warnings": ["只解压当前一层；内含压缩包可继续调用解压工具，其他文件按类型选择读取工具。"],
    }, target.artifacts
