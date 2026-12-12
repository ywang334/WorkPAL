"""Exercise the office entry points and check the downloaded files independently."""

import csv
import io
from pathlib import Path
from unittest.mock import AsyncMock

import openpyxl
from docx import Document
from PIL import Image
from pypdf import PdfReader, PdfWriter

from packages.adapters.platform_store import messages, executions
from packages.contracts.common import now, uid
from tests.pdf_fixtures import table_pdf
from tests.test_office_platform import headers, upload, wait_execution
from tests.test_office_platform import office as office_fixture

office = office_fixture


def conversation(client):
    return client.post(
        "/api/v1/conversations",
        headers=headers(client),
        json={"agent_id": "builtin-agent-general-assistant"},
    ).json()["id"]


def turn(client, chat, content, files=()):
    res = client.post(
        "/api/v1/conversations/" + chat + "/messages",
        headers=headers(client),
        json={"content": content, "attachment_ids": [f["id"] for f in files]},
    )
    assert res.status_code == 202, res.text
    result = wait_execution(client, res.json()["id"])
    assert result["status"] == "succeeded", result
    return result


def downloaded(client, run):
    return [client.get(f["download_url"]).content for f in run["files"]]


def test_batch_uses_one_text_review_and_preserves_layout(office):
    app, client = office
    model = app.state.client
    model.office_chat = AsyncMock(
        side_effect=AssertionError("plain conversion should use the tool")
    )
    model.office_observe = AsyncMock(return_value="抽查两份原件及产物，编号一致。")
    files = [
        upload(
            client,
            "东.csv",
            '编号,名称,数量\r\n001,"中文,换行\n文本",17\r\n009,=1+1,3\r\n'.encode("gb18030"),
        ),
        upload(client, "西.csv", "编号,数量\r\n0976,932".encode()),
    ]
    result = turn(client, conversation(client), "把CSV转为Excel", files)
    assert len(result["files"]) == 2 and result["result"]["review"]["sampled"] == 2
    statuses = [event.get("summary", event["label"]) for event in result["events"]]
    expected = ["已收到文件「东.csv」、「西.csv」", "正在将「东.csv」转换为 Excel", "已生成「东.xlsx」",
                "正在将「西.csv」转换为 Excel", "已生成「西.xlsx」", "正在抽样核对「东.xlsx」、「西.xlsx」的内容"]
    assert [s for s in statuses if s in expected] == expected
    prompt, imgs = model.office_observe.await_args.args
    assert not imgs and all(
        word in prompt for word in ["0976", "009", "东.xlsx", "西.xlsx", "原件", "产物"]
    )
    model.office_observe.assert_awaited_once()
    model.office_chat.assert_not_awaited()
    raw = dict(zip([f["name"] for f in result["files"]], downloaded(client, result)))
    sheet = openpyxl.load_workbook(io.BytesIO(raw["东.xlsx"])).active
    assert list(sheet.values) == [
        ("编号", "名称", "数量"),
        ("001", "中文,换行\n文本", 17),
        ("009", "=1+1", 3),
    ]
    assert sheet["B3"].data_type == "s" and sheet.freeze_panes == "A2"
    assert (
        sheet.auto_filter.ref == "A1:C3"
        and sheet["A1"].font.bold
        and len(sheet.conditional_formatting)
    )


def test_multisheet_csv_and_failed_review_still_downloadable(office):
    app, client = office
    app.state.client.office_observe = AsyncMock(side_effect=TimeoutError())
    w = openpyxl.Workbook()
    for i, s in enumerate([w.active, w.create_sheet("二月")]):
        s.append(["编码", "空列", "数值"])
        s.append([7, None, 3 + i])
        s["A2"].number_format = "0000"
        s.append(["=1+1", "甲,乙", 6])
    f = io.BytesIO()
    w.save(f)
    source = upload(client, "月份.xlsx", f.getvalue())
    result = turn(client, conversation(client), "Excel转CSV", [source])
    assert result["result"]["review"]["status"] == "unavailable"
    app.state.client.office_observe.assert_awaited_once()
    assert len(result["files"]) == 2
    for raw in downloaded(client, result):
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        assert rows[1][0] == "0007" and rows[2][:2] == ["'=1+1", "甲,乙"]
    assert "公式无缓存值" in result["result"]["message"]


def test_document_round_trip_and_text_structure(office):
    app, client = office
    app.state.client.office_observe = AsyncMock(return_value="已回读")
    chat = conversation(client)
    data = "# 项目纪要\n\n正文 Ω-273\n\n| 类别 | 值 |\n| --- | --- |\n| 北区 | 12 |\n\n## 末节"
    word = turn(client, chat, "Markdown转Word", [upload(client, "源.md", data.encode())])
    doc = Document(io.BytesIO(downloaded(client, word)[0]))
    assert [p.text for p in doc.paragraphs] == ["项目纪要", "正文 Ω-273", "末节"]
    assert doc.tables[0].cell(1, 0).text == "北区"
    for suffix in ["Markdown", "TXT"]:
        out = turn(client, chat, "Word转" + suffix, word["files"])
        text = downloaded(client, out)[0].decode()
        assert text.index("正文 Ω-273") < text.index("北区") < text.index("末节")
        assert text.count("项目纪要") == 1
    assert app.state.client.office_observe.await_count == 3


def test_scanned_page_only_uses_pixels_for_missing_content_and_final_review(office):
    app, client = office
    pure = PdfReader(io.BytesIO(table_pdf(1, image=False)))
    photo = PdfReader(io.BytesIO(table_pdf(1, text=False)))
    w = PdfWriter()
    w.add_page(pure.pages[0])
    w.add_page(photo.pages[0])
    raw = io.BytesIO()
    w.write(raw)
    app.state.client.office_observe = AsyncMock(
        side_effect=['{"text":"","tables":[[["Item","Qty"],["Box","43"]]],"note":""}', "抽样已核对"]
    )
    app.state.office.runner.scan_page = app.state.office.scan_page
    run = turn(
        client, conversation(client), "PDF转Excel", [upload(client, "清单.pdf", raw.getvalue())]
    )
    assert app.state.client.office_observe.await_count == 2
    assert sum("模型核验" in e["label"] for e in run["events"]) == 1
    assert run["result"]["review"]["method"] == "visual"
    statuses = [event.get("summary", event["label"]) for event in run["events"]]
    expected = ["已收到请求，等待开始处理", "已收到文件「清单.pdf」",
                "正在提取「清单.pdf」中的表格并写入 Excel", "正在识别「清单.pdf」第 2 页的扫描内容",
                "已生成「清单.xlsx」", "正在对照原页图像核验「清单.xlsx」的内容"]
    assert [status for status in statuses if status in expected] == expected
    assert "正在思考" not in statuses
    assert all(len(call.args[1]) == 1 for call in app.state.client.office_observe.await_args_list)
    book = openpyxl.load_workbook(io.BytesIO(downloaded(client, run)[0]))
    assert book["第2页_表1"]["B2"].value == "43" and book["第1页_表1"]["C2"].value == "0012"
    assert "图像" in book["转换说明"]["E3"].value


def test_conversation_rounds_reload_reuse_and_history_over_200(office):
    app, client = office
    chat = conversation(client)
    other = conversation(client)
    image = io.BytesIO()
    Image.new("RGB", (12, 6), "blue").save(image, format="PNG")
    file = upload(client, "图卡.png", image.getvalue())

    async def echo(snapshot, history, files, token, session):
        assert file["id"] in {f["id"] for f in files}
        if history[-1]["files"]:
            assert snapshot["_images"][0]["url"].startswith("data:image/png;base64,")
        else:
            assert "_images" not in snapshot
        return "收到 " + history[-1]["content"]

    app.state.client.office_chat = echo
    for i in range(32):
        run = turn(client, chat, "顺序 " + str(i), [file] if i == 0 else [])
        assert run["result"]["message"] == "收到 顺序 " + str(i)
        if i == 6:
            turn(client, other, "共享同一附件", [file])
    base = "/api/v1/conversations/" + chat + "/messages"
    current = client.get(base).json()["items"]
    assert len(current) == 64 and [r["content"] for r in current[::2]] == [
        "顺序 " + str(i) for i in range(32)
    ]
    with app.state.office.p.engine.begin() as c:
        owner = (
            c.execute(executions.select().where(executions.c.id == run["id"]))
            .mappings()
            .one()["owner_id"]
        )
        for i in range(174):
            eid = uid()
            m = {
                "id": uid(),
                "role": "assistant",
                "content": str(i),
                "execution_id": eid,
                "files": [],
                "created_at": now(),
            }
            c.execute(
                executions.insert().values(
                    id=eid,
                    owner_id=owner,
                    status="succeeded",
                    data={
                        "conversation_id": chat,
                        "created_at": m["created_at"],
                        "events": [],
                        "kind": "agent",
                    },
                )
            )
            c.execute(messages.insert().values(id=m["id"], conversation_id=chat, data=m))
    assert len(client.get(base).json()["items"]) == 238
    runs = client.get("/api/v1/executions", params={"conversation_id": chat}).json()
    assert len(runs) == 206 and len({r["id"] for r in runs}) == 206


def test_same_columns_new_caption_starts_a_separate_table(tmp_path):
    from pypdf.generic import DecodedStreamObject, NameObject
    from packages.adapters.office_pdf import pdf_to_excel

    source = PdfReader(io.BytesIO(table_pdf(3, image=False)))
    writer = PdfWriter()
    for index, page in enumerate(source.pages):
        page = writer.add_page(page)
        caption = "Shipping" if index < 2 else "Returns"
        stream = DecodedStreamObject()
        stream.set_data(
            page.get_contents().get_data() + f"\nBT /F1 12 Tf 50 735 Td ({caption}) Tj ET".encode()
        )
        page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "caption.pdf"
    writer.write(path)
    metrics, files = pdf_to_excel({}, {"file_id": path}, tmp_path)
    book = openpyxl.load_workbook(files[0]["path"])
    assert metrics["continuation_groups"] == 1 and metrics["consolidated_rows"] == 6
    assert book.active.title == "连续表1" and book["第3页_表1"].sheet_state == "visible"
    assert (
        "Pump-3" not in str(list(book.active.values)) and book["第3页_表1"]["A2"].value == "Pump-3"
    )


def test_pdf_to_plain_text_uses_tools_and_preserves_page_order(office):
    app, client = office
    app.state.client.office_chat = AsyncMock(side_effect=AssertionError("unnecessary planning"))
    app.state.client.office_observe = AsyncMock(return_value="页序已核对")
    result = turn(
        client, conversation(client), "PDF转TXT", [upload(client, "清单.pdf", table_pdf(3))]
    )
    pages = downloaded(client, result)[0].decode().split("\f")
    assert len(pages) == 3 and all(f"Pump-{i + 1}" in page for i, page in enumerate(pages))
    app.state.client.office_chat.assert_not_awaited()
    app.state.client.office_observe.assert_awaited_once()
    assert result["result"]["review"]["method"] == "text"


def test_literal_text_and_readable_markdown_export(tmp_path):
    from packages.adapters.office_tools import validate_arguments
    from packages.adapters.office_worker import execute

    source = tmp_path / "输入.txt"
    source.write_text("# 原样保留\n- 原文前缀\n\n末行")
    args = validate_arguments("generate_document", {"source_file_id": "t", "title": ""})
    _, artifacts = execute("generate_document", args, {"source_file_id": str(source)}, tmp_path)
    assert [p.text for p in Document(artifacts[0]["path"]).paragraphs] == [
        "# 原样保留",
        "- 原文前缀",
        "",
        "末行",
    ]
    md = tmp_path / "数据.md"
    md.write_text("# 名单\n\n| 地区 | 数量 |\n| --- | --- |\n| 东区 | 13 |\n\n- 已查")
    args = validate_arguments("export_text", {"source_file_id": "m", "filename": "数据.txt"})
    _, artifacts = execute("export_text", args, {"source_file_id": str(md)}, tmp_path)
    out = Path(artifacts[0]["path"]).read_text()
    assert "地区\t数量\n东区\t13" in out and "• 已查" in out and "---" not in out


def test_cancelled_request_is_closed_in_the_next_model_context(office):
    import asyncio
    import time

    app, client = office
    chat = conversation(client)

    async def delayed(*args):
        await asyncio.sleep(30)

    app.state.client.office_chat = delayed
    path = "/api/v1/conversations/" + chat + "/messages"
    start = client.post(path, headers=headers(client), json={"content": "整理待办"}).json()
    for _ in range(100):
        if client.get("/api/v1/executions/" + start["id"]).json()["status"] == "running":
            break
        time.sleep(0.02)
    response = client.post("/api/v1/executions/" + start["id"] + "/cancel", headers=headers(client))
    assert response.json()["status"] == "cancelled"

    async def reply(snapshot, *args):
        history = snapshot["_context"].values["history"]
        assert [(m["role"], m["content"]) for m in history] == [
            ("user", "整理待办"),
            ("assistant", "用户已停止。该轮已结束。"),
        ]
        return "已收到"

    app.state.client.office_chat = reply
    result = turn(client, chat, "仅回复已收到")
    assert result["result"]["message"] == "已收到"
    assert len(client.get(path).json()["items"]) == 3
