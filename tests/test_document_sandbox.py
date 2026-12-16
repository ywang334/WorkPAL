"""Offline tests against the same disposable guests used by the assistant."""

import asyncio
import io
import json
from zipfile import ZipFile

import docx
import openpyxl
import pytest
from PIL import Image

from packages.domain.core import DomainError
from packages.workpal import configuration
from tests.test_office_conversion_review import conversation, downloaded, turn
from tests.test_office_platform import office as office_fixture
from tests.test_office_platform import upload
from tests.workspace import execute_sample, sample_turn

office = office_fixture


async def execute(directory, code, *files, language="document", **changes):
    directory.mkdir(exist_ok=True)
    cfg = configuration()
    limits = {**cfg["code_execution"], "file_bytes": cfg["uploads"]["file_bytes"], **changes}
    sources = [(src, f"/inputs/{idx}/{src.name}") for idx, src in enumerate(files)]
    return await execute_sample(
        json.dumps(code) if language == "document" else code,
        sources,
        directory,
        limits,
        language=language,
    )


def products(result):
    assert not result.get("error"), result
    return {name: path for path, name in result["products"]}


def word():
    stream = io.BytesIO()
    document = docx.Document()
    document.add_heading("中文文档 WorkPAL", 1)
    document.add_paragraph("Good Morning")
    document.save(stream)
    return stream.getvalue()


async def test_official_recalc_preserves_original_and_formula(tmp_path):
    source = tmp_path / "工作 表.xlsx"
    book = openpyxl.Workbook()
    book.active.append([2, 3, "=A1+B1"])
    book.save(source)
    original = source.read_bytes()
    response = await execute(tmp_path / "calc", [["xlsx/recalc.py", "@0", "45"]], source)
    result = products(response)[source.name].read_bytes()
    assert source.read_bytes() == original
    assert openpyxl.load_workbook(io.BytesIO(result)).active["C1"].value == "=A1+B1"
    assert openpyxl.load_workbook(io.BytesIO(result), data_only=True).active["C1"].value == 5
    assert '"total_errors": 0' in response["stdout"]


async def test_word_poppler_ocr_and_pdf_javascript(tmp_path):
    src = tmp_path / "校对 稿.docx"
    src.write_bytes(word())
    results = await execute(
        tmp_path / "render",
        [
            ["pandoc", "-t", "markdown", "@0"],
            ["markitdown", "@0", "-o", "内容.md"],
            [
                "python",
                "/skills/docx/scripts/office/soffice.py",
                "--headless",
                "--convert-to",
                "pdf",
                "@0",
            ],
            ["pdftotext", "校对 稿.pdf", "-"],
            ["qpdf", "--check", "校对 稿.pdf"],
            ["pdftk", "校对 稿.pdf", "dump_data_utf8"],
            ["pdf/check_fillable_fields.py", "校对 稿.pdf"],
            ["pdf/convert_pdf_to_images.py", "校对 稿.pdf", "/output"],
            ["pdftoppm", "-scale-to", "1450", "-singlefile", "-png", "校对 稿.pdf", "/tmp/p"],
            ["pytesseract", "-l", "chi_sim+eng", "/tmp/p.png"],
        ],
        src,
    )
    outputs = products(results)
    assert outputs["校对 稿.pdf"].read_bytes().startswith(b"%PDF")
    assert "中文文档" in outputs["内容.md"].read_text()
    assert "NumberOfPages: 1" in results["stdout"]
    assert results["stdout"].count("Good Morning") >= 3
    assert "does not have fillable" in results["stdout"]
    with Image.open(outputs["page_1.png"]) as page:
        assert max(page.size) <= 1000 and page.convert("L").getextrema()[0] < 120
    pdf = tmp_path / "渲染.pdf"
    pdf.write_bytes(outputs["校对 稿.pdf"].read_bytes())
    js = await execute(
        tmp_path / "pdfjs",
        """
const data=fs.readFileSync(inputs[0])
const {PDFDocument}=require('pdf-lib')
const pdfjs=await import('pdfjs-dist/legacy/build/pdf.mjs')
const document=await pdfjs.getDocument({data:new Uint8Array(data),useWasm:false,isEvalSupported:false}).promise
console.log(document.numPages,(await PDFDocument.load(data)).getPageCount())
""",
        pdf,
        language="javascript",
    )
    assert not products(js) and "1 1" in js["stdout"]


async def test_official_theme_word_validation_and_slides(tmp_path):
    response = await execute(
        tmp_path / "js",
        """
const {Document,Packer,Paragraph}=require("docx")
const {applyTheme}=require("/skills/pptx/scripts/apply_theme.js")
const React = require("react")
const {renderToStaticMarkup}=require("react-dom/server")
const {FaCheck}=require("react-icons/fa")
const sharp=require("sharp")
sharp.concurrency(1)
const icon=renderToStaticMarkup(React.createElement(FaCheck,{size:60,color:"#248246"}))
fs.writeFileSync("图标.png", await sharp(Buffer.from(icon)).png().toBuffer())
const w=new Document({sections:[{children:[new Paragraph("正文")]}]})
fs.writeFileSync("输出.docx", await Packer.toBuffer(w))
const deck=new PptxGenJS()
deck.addSlide().addText("演示标题", {x:1,y:1,w:7,h:2})
fs.writeFileSync("结果.pptx",await deck.write({outputType:"nodebuffer"}))
const keys="dk1 lt1 dk2 lt2 accent1 accent2 accent3 accent4 accent5 accent6 hlink folHlink".split(" ")
await applyTheme("结果.pptx",{name:"WorkPAL",colors:Object.fromEntries(keys.map(k=>[k,"224477"]))})
const res=require("node:child_process").spawnSync("node",["--version"])
if (res.status !== 0) throw Error("subprocess failed")
""",
        language="javascript",
    )
    files = products(response)
    assert files["图标.png"].read_bytes().startswith(b"\x89PNG")
    with ZipFile(files["结果.pptx"]) as deck:
        assert b"WorkPAL" in deck.read("ppt/theme/theme1.xml")
    for name in ("输出.docx", "结果.pptx"):
        (tmp_path / name).write_bytes(files[name].read_bytes())
    response = await execute(
        tmp_path / "validate",
        [
            ["unpack", "@0", "/tmp/word"],
            ["docx/merge_runs.py", "/tmp/word"],
            ["pack", "/tmp/word", "整理.docx"],
            ["docx/office/validate.py", "整理.docx"],
            ["pptx/slide_text.py", "@1"],
            ["pptx/thumbnail.py", "@1", "预览"],
        ],
        tmp_path / "输出.docx",
        tmp_path / "结果.pptx",
    )
    outputs = products(response)
    assert "演示标题" in response["stdout"]
    assert docx.Document(outputs["整理.docx"]).paragraphs[0].text == "正文"
    with Image.open(outputs["预览.jpg"]) as thumbnail:
        assert thumbnail.width > 100


@pytest.mark.parametrize(
    "row",
    [
        ["pdfinfo", "@2"],
        ["copy", "@0", "@0"],
        ["/skills/pdf/scripts/../../../tmp/check.py"],
    ],
)
async def test_missing_commands_and_readonly_inputs(tmp_path, row):
    src = tmp_path / "input.txt"
    src.write_text("intact")
    result = await execute(tmp_path / "out", [row], src)
    assert result.get("error") and not result.get("products")
    assert src.read_text() == "intact"


async def test_cancel_and_failure_do_not_publish_partial_files(tmp_path):
    src = tmp_path / "源.docx"
    src.write_bytes(word())
    failed = await execute(tmp_path / "fail", [["copy", "@0", "copy.docx"], ["not-a-command"]], src)
    assert "error" in failed and not failed.get("products")
    running = asyncio.create_task(
        execute(
            tmp_path / "cancel", [["soffice", "--convert-to", "pdf", "@0"] for _ in range(9)], src
        )
    )
    await asyncio.sleep(0.075)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)
    assert not list((tmp_path / "cancel").iterdir())


def test_document_authorization_and_delivery(office):
    app, client = office
    source = upload(client, "报告.docx", word())
    unrelated = upload(client, "其他.docx", word())

    async def reply(snapshot, history, files, token, on_session):
        on_session("ses_document_test")
        request = {
            "file_ids": [source["id"]],
            "commands": [["soffice", "--convert-to", "pdf", "@0"]],
        }
        with pytest.raises(DomainError):
            await sample_turn(
                app.state.chat, token, "run_document", dict(request, file_ids=[unrelated["id"]])
            )
        result = await sample_turn(app.state.chat, token, "run_document", request)
        assert result["files"][0]["name"] == "报告.pdf"
        return "已生成报告。"

    app.state.client.chat_turn = reply
    data = downloaded(client, turn(client, conversation(client), "转成 PDF", [source]))
    assert len(data) == 1 and data[0].startswith(b"%PDF")
