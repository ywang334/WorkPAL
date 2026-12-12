"""Real archive decoding, file isolation and extract-then-read assistant flow."""

import io
import struct
import zipfile
from pathlib import Path

import openpyxl
import pytest

from packages.adapters import office_archives
from packages.adapters.office_archives import extract_archive
from tests.test_office_extra_tools import run
from tests.test_office_platform import headers, register, upload, wait_execution
from tests.test_office_platform import office as office_fixture

office = office_fixture
FIXTURES = Path(__file__).parent / "fixtures" / "archives"


def zipped(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries:
            archive.writestr(name, content)
    return buffer.getvalue()


def test_zip_downloads_preserve_bytes_paths_duplicates_empty_and_unknown_files(office):
    _, client = office
    entries = [("部门甲/材料.txt", "甲内容"), ("部门乙/材料.txt", "乙内容"),
               ("空文件.txt", b""), ("图像.bin", b"\0\xff\x01"), ("目录/", b"")]
    file = upload(client, "中文.zip", zipped(entries))
    result = run(client, "extract_archive", {"file_id": file["id"]})
    assert result["result"]["file_count"] == 4
    files = result["files"]
    assert [f["name"] for f in files] == ["材料.txt", "材料 (2).txt", "空文件.txt", "图像.bin"]
    assert [client.get(f["download_url"]).content for f in files] == [
        "甲内容".encode(), "乙内容".encode(), b"", b"\0\xff\x01"]
    assert result["result"]["members"][1]["source_path"] == "部门乙/材料.txt"
    read = run(client, "read_document", {"file_id": files[0]["id"]})
    assert read["result"]["text"] == "甲内容"
    register(client, "archive-other-user")
    assert client.get(files[0]["download_url"]).status_code == 404
    rejected = client.post("/api/v1/tool-executions", headers=headers(client),
                           json={"tool": "extract_archive", "arguments": {"file_id": file["id"]}})
    assert rejected.status_code == 404


@pytest.mark.parametrize("name", ["../outside.txt", "/root/out.txt", "C:\\out.txt",
                                  "folder/../../out.txt", "file.txt:payload", "a\n.txt"])
def test_paths_are_rejected_without_persisting_partial_files(office, name):
    _, client = office
    file = upload(client, "不安全.zip", zipped([("先读.txt", "先读"), (name, "不应写出")]))
    result = run(client, "extract_archive", {"file_id": file["id"]}, False)
    assert "路径" in result["error"] and not result["files"]


def test_zip_links_encryption_corruption_and_limits(tmp_path, monkeypatch):
    path = tmp_path / "source.zip"
    output = tmp_path / "out"
    output.mkdir()
    link = zipfile.ZipInfo("link")
    link.create_system = 3
    link.external_attr = 0o120777 << 16
    path.write_bytes(zipped([(link, "outside")]))
    with pytest.raises(ValueError, match="特殊条目"):
        extract_archive(path, output)
    raw = bytearray(zipped([("a.txt", "hello")]))
    # Password flag on both local header and central directory.
    for position in [6, raw.index(b"PK\x01\x02") + 8]:
        struct.pack_into("<H", raw, position, struct.unpack_from("<H", raw, position)[0] | 1)
    path.write_bytes(raw)
    with pytest.raises(ValueError, match="加密"):
        extract_archive(path, output)
    path.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="损坏"):
        extract_archive(path, output)
    path.write_bytes(zipped([("oversize.txt", "x" * 500)]))
    monkeypatch.setenv("OFFICE_MAX_FILE_BYTES", "100")
    with pytest.raises(ValueError, match="单个文件"):
        extract_archive(path, output)
    monkeypatch.setenv("OFFICE_MAX_FILE_BYTES", "1000")
    monkeypatch.setattr(office_archives, "MAX_TOTAL_BYTES", 100)
    with pytest.raises(ValueError, match="总大小"):
        extract_archive(path, output)


@pytest.mark.parametrize("fixture,expected", [
    ("test_read_format_rar_noeof.rar", b"test text document\r\n"),
    ("test_read_format_rar5_stored.rar", b"hello libarchive test suite!\n"),
    ("test_read_format_rar5_compressed.rar", b"".join(
        struct.pack("<I", max(0, k*k-3*k+1)) for k in range(1, 301))),
])
def test_rar_versions_decode_real_bytes_in_worker(office, fixture, expected):
    _, client = office
    file = upload(client, fixture, (FIXTURES / fixture).read_bytes())
    result = run(client, "extract_archive", {"file_id": file["id"]})
    assert len(result["files"]) == 1
    assert client.get(result["files"][0]["download_url"]).content == expected


def test_rar_windows_paths_and_duplicates(office):
    _, client = office
    file = upload(client, "windows.rar", (FIXTURES / "test_read_format_rar_windows.rar").read_bytes())
    result = run(client, "extract_archive", {"file_id": file["id"]})
    assert [f["name"] for f in result["files"]] == ["test.txt", "test (2).txt", "testshortcut.lnk"]
    assert client.get(result["files"][0]["download_url"]).content == b"test text file\r\n"


def test_solid_rar5_files_preserve_dictionary_and_contents(office):
    _, client = office
    file = upload(client, "solid.rar", (FIXTURES / "test_read_format_rar5_multiple_files_solid.rar").read_bytes())
    result = run(client, "extract_archive", {"file_id": file["id"]})
    assert len(result["files"]) == 4
    for index, file in enumerate(result["files"], 1):
        expected = b"".join(struct.pack("<I", max(0, k*k-3*k+1+index)) for k in range(1, 1025))
        assert client.get(file["download_url"]).content == expected


def test_configured_member_limit_leaves_no_registered_files(office, tmp_path, monkeypatch):
    import json
    from packages.workpal import configuration
    site = {**configuration(), "office_limits": {**configuration()["office_limits"], "archive_files": 100}}
    config = tmp_path / "site.json"
    config.write_text(json.dumps(site))
    monkeypatch.setenv("WORKPAL_CONFIG", str(config))
    _, client = office
    file = upload(client, "many.zip", zipped([(f"{i}.txt", "hello") for i in range(101)]))
    result = run(client, "extract_archive", {"file_id": file["id"]}, False)
    assert "100 个文件" in result["error"] and not result["files"]


@pytest.mark.parametrize("fixture", ["test_read_format_rar5_symlink.rar",
                                     "test_read_format_rar5_multiarchive.part01.rar"])
def test_rar_links_and_missing_volumes_do_not_produce_partial_results(office, fixture):
    _, client = office
    file = upload(client, fixture, (FIXTURES / fixture).read_bytes())
    result = run(client, "extract_archive", {"file_id": file["id"]}, False)
    assert not result["files"]


def test_assistant_extracts_nested_archive_then_reads_real_xlsx(office):
    app, client = office
    book = openpyxl.Workbook()
    book.active.append(["人员", "工时"])
    book.active.append(["测试人员", 7])
    raw = io.BytesIO()
    book.save(raw)
    book.close()
    inner = zipped([("表格/工作.xlsx", raw.getvalue())])
    source = upload(client, "资料.zip", zipped([("附件.zip", inner)]))

    async def assistant(snapshot, history, files, token, on_session):
        assert "extract_archive" in snapshot["content"]["tools"]
        assert "extract_archive" in snapshot["skills"][0]["markdown"]
        on_session("ses_archive_test")
        first = await app.state.office.call(token, "extract_archive", {"file_id": files[0]["id"]})
        second = await app.state.office.call(token, "extract_archive", {"file_id": first["files"][0]["id"]})
        result = await app.state.office.call(token, "read_table", {"file_id": second["files"][0]["id"]})
        assert result["rows"] == [{"人员": "测试人员", "工时": 7}]
        return "已读取压缩包内的表格，测试人员工时为 7。"

    app.state.client.office_chat = assistant
    conversation = client.post("/api/v1/conversations", json={"agent_id": "builtin-agent-general-assistant"},
                               headers=headers(client)).json()
    response = client.post(f"/api/v1/conversations/{conversation['id']}/messages",
                           json={"content": "读压缩包里的表格", "attachment_ids": [source["id"]]},
                           headers=headers(client))
    assert response.status_code == 202
    result = wait_execution(client, response.json()["id"])
    assert result["status"] == "succeeded", result
    assert len(result["files"]) == 2
    assert "7" in result["result"]["message"]


@pytest.mark.parametrize("codec,encoding", [("gbk", "auto"), ("utf-8", "auto"), ("big5", "big5")])
def test_legacy_zip_and_unicode_extra_names(tmp_path, codec, encoding):
    import zlib
    name = "報告/材料.txt" if codec == "big5" else "部门/材料.txt"
    raw = name.encode(codec)
    placeholder = "x" * len(raw)
    info = zipfile.ZipInfo(placeholder)
    translated = "原件/核对.txt"
    extra = b"\x01" + struct.pack("<I", zlib.crc32(raw)) + translated.encode()
    for n, expected in enumerate([name, translated]):
        if n:
            info.extra = struct.pack("<HH", 0x7075, len(extra)) + extra
        path = tmp_path / "legacy.zip"
        path.write_bytes(zipped([(info, b"ok")]).replace(placeholder.encode(), raw))
        dest = tmp_path / str(n)
        dest.mkdir()
        result, artifacts = extract_archive(path, dest, encoding)
        assert result["members"][0]["source_path"] == expected
        assert artifacts[0]["name"] == expected.split("/")[-1]
        assert Path(artifacts[0]["path"]).read_bytes() == b"ok"


def test_rar4_legacy_chinese_name(tmp_path):
    import zlib
    def header(kind, flags, fields):
        raw = struct.pack("<BHH", kind, flags, 7 + len(fields)) + fields
        return struct.pack("<H", zlib.crc32(raw) & 0xffff) + raw
    name, content = "资料.txt".encode("gbk"), b"ok"
    file_fields = struct.pack("<IIBIIBBHI", 2, 2, 2, zlib.crc32(content), 0, 20, 0x30, len(name), 0x20)
    source = tmp_path / "legacy.rar"
    source.write_bytes(b"Rar!\x1a\x07\x00" + header(0x73, 0, bytes(6))
                       + header(0x74, 0x8000, file_fields + name) + content + header(0x7b, 0, b""))
    result, artifacts = extract_archive(source, tmp_path)
    assert result["members"][0]["name"] == "资料.txt"
    assert Path(artifacts[0]["path"]).read_bytes() == content
