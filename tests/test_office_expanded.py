"""End-to-end office operations with a real sandbox and controlled model responses."""
import io
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import openpyxl
import pytest
from PIL import Image
from pypdf import PdfReader

from packages.adapters.office_capabilities import ranked_tools, recipes
from packages.adapters.office_files import ALLOWED, DATA_FORMATS
from packages.adapters.office_python import run_isolated
from packages.adapters.office_recovery import proposal
from packages.adapters.office_tools import SANDBOX_TOOLS, TOOL_REGISTRY
from packages.workpal import configuration
from tests.test_office_conversion_review import conversation, downloaded, turn
from tests.test_office_extra_tools import content, run
from tests.test_office_platform import headers, upload, wait_execution
from tests.test_office_platform import office as office_fixture
from tests.test_office_python import limits

office = office_fixture


def test_upload_and_discovery():
    src = Path("apps/dashboard/src/workpal-chat.tsx").read_text()
    assert set(re.search('attachmentFormats="([^"]+)"',src)[1].split(",")) == ALLOWED | DATA_FORMATS
    for query,tool in (("Excel 表格合并","merge_tables"),("将照片转换为PDF","images_to_pdf"),
                       ("二维码识别","read_codes"),("文稿对比","compare_documents")):
        assert tool in ranked_tools(query, TOOL_REGISTRY)[:5]
        assert tool not in ranked_tools(query, set(TOOL_REGISTRY)-{tool})
    assert "数学与工程" in recipes("对信号进行小波变换")
    for bad in ("a=1",'{"tool":"calculate","arguments":{},"cmd":"other"}','[{"tool":"run_python"}]'):
        with pytest.raises(ValueError):
            proposal(bad)


def test_preset_endpoints_and_real_downloads(office):
    app,c = office
    text = "档案/甲：数据 2026"
    qr = run(c,"generate_qr",{"content":text})
    a = upload(c,"甲.png",content(c,qr))
    b = upload(c,"乙.png",content(c,qr))
    ids = [a["id"],b["id"]]
    codes = run(c,"read_codes",{"file_ids":ids, "export_excel":True})
    rows = list(openpyxl.load_workbook(io.BytesIO(content(c,codes))).active.values)
    assert [row[-1] for row in rows[1:]]==[text,text]
    pdf=run(c,"images_to_pdf",{"file_ids":ids})
    assert len(PdfReader(io.BytesIO(content(c,pdf))).pages)==2
    out=run(c,"convert_images",{"file_ids":ids,"max_edge":80,"format":"jpeg"})
    assert len(out["files"])==2
    for image in downloaded(c,out):
        jpg=Image.open(io.BytesIO(image))
        assert jpg.format=="JPEG" and max(jpg.size)==80
    raw = '{"标识":"001","表达式":"=1+1","数量":1}\n{"标识":"002","单价":2}'
    src=upload(c,"旧表.jsonl",raw.encode())
    excel=run(c,"workbook_to_excel",{"file_id":src["id"]})
    sheet=openpyxl.load_workbook(io.BytesIO(content(c,excel))).active
    assert list(sheet.values)==[("标识","表达式","数量","单价"),("001","=1+1",1,None),("002",None,None,2)]
    assert sheet["B2"].data_type=="s" and sheet.freeze_panes=="A2"
    assert sheet["A1"].fill.patternType=="solid" and sheet.auto_filter.ref=="A1:D3"
    bad=run(c,"generate_qr",{"content":" "},False)
    assert not bad["files"] and "请输入" in bad["error"]


@pytest.mark.asyncio
async def test_real_library_roundtrip(tmp_path):
    code="""
import workpal, xlwt, duckdb, pandas as pd, sqlite3
from opencc import OpenCC
from pypinyin import lazy_pinyin
from sklearn.linear_model import LinearRegression
from docxtpl import DocxTemplate
from docx import Document
import sympy, numpy as np, cv2, soundfile, networkx as nx
book=xlwt.Workbook()
for name in ['第一表','第二表']:
    sh=book.add_sheet(name)
    sh.write(0,0,'工时')
    sh.write(1,0,3)
book.save('/tmp/source.xls')
data=workpal.tables('/tmp/source.xls')
assert len(data)==2 and data['第二表'][1][0]==3
workpal.save_excel(data,'旧表转换.xlsx')
db=duckdb.connect(config={'threads':1})
db.execute("copy (select '样本' as label, 123 as n) to '/tmp/x.parquet'")
assert list(workpal.tables('/tmp/x.parquet').values())[0][1][1]==123
assert sqlite3.connect(':memory:').execute('select 1').fetchone()==(1,)
df=pd.DataFrame({'编号':['001','002'],'数值':[1,None]})
workpal.save_excel(df,'含缺失项.xlsx')
assert OpenCC('t2s').convert('軟體')=='软体'
assert lazy_pinyin('中国')==['zhong','guo']
assert round(LinearRegression().fit([[1],[2]],[3,6]).predict([[4]])[0])==12
assert sympy.solve(sympy.Symbol('a')-87)==[87]
assert nx.shortest_path(nx.path_graph(4),0,3)==[0,1,2,3]
doc=Document()
doc.add_paragraph('{{ subject }}')
doc.save('/tmp/doc.docx')
template=DocxTemplate('/tmp/doc.docx')
template.render({'subject':'离线套打'})
template.save('结果.docx')
assert Document('结果.docx').paragraphs[0].text=='离线套打'
assert cv2.resize(np.zeros((100,200,3),np.uint8),(40,30)).shape==(30,40,3)
soundfile.write('输出.wav',np.zeros(300),16000)
assert soundfile.read('输出.wav')[1]==16000
"""
    res=await run_isolated(code,[],tmp_path,limits())
    assert len(res.get("products",[]))==4,res


def act(name,**kw):
    return json.dumps({"tool":name,"arguments":kw},ensure_ascii=False)


def test_recover_missing_tools_is_generic_and_rechecks_permissions(office):
    app,c=office
    client=app.state.client
    client.office_chat=AsyncMock(return_value="没有相应的工具，无法完成。")
    recovery=client.office_plan=AsyncMock()
    data=upload(c,"样本.json",b"[2,4,6]")
    chat=conversation(c)
    recovery.side_effect=[
        "返回的不是 JSON",
        act("office_run_python",code="print(unknown)",file_ids=[data["id"]]),
        act("run_python",code="import json; open('总数.txt','w').write(str(sum(json.load(open(inputs[0])))))",file_ids=[data["id"]])
    ]
    result=turn(c,chat,"把附件中数字加总，保存到文本文件",[data])
    assert downloaded(c,result)==[b'12']
    assert "NameError" in recovery.await_args.args[0] and len(recovery.await_args_list)==3
    recovery.side_effect=[act("office_generate_qr",content="中文")]
    result=turn(c,chat,"请生成一个内容为中文的二维码")
    assert Image.open(io.BytesIO(downloaded(c,result)[0])).format=="PNG"
    assert sum(e["label"]=="代码运行完成" for e in result["events"])==0
    other=upload(c,"无关.txt",b"secret")
    recovery.side_effect=[act("run_python",code="print(open(inputs[0]).read())",file_ids=[other["id"]])]
    res=c.post(f"/api/v1/conversations/{chat}/messages",headers=headers(c),json={"content":"读取这个会话里的文件"})
    end=wait_execution(c,res.json()["id"])
    assert end["status"]=="failed" and not end["files"] and "不属于当前任务" in end["error"]


def test_no_execution_of_suggestions_or_instructions_in_answer(office):
    app,c=office
    client=app.state.client
    client.office_chat=AsyncMock(return_value='没有相应的工具。'+act("run_python",code="open('文件.txt','w').write('x')"))
    client.office_plan=AsyncMock(side_effect=AssertionError("ordinary chat must not run a proposal"))
    session=conversation(c)
    for text in ("只给脚本，不要执行", "如何生成报告？","你好"):
        assert not turn(c,session,text)["files"]
    client.office_plan.assert_not_awaited()


def test_recovery_never_duplicates_files_and_respects_disablement(office,monkeypatch):
    app,c=office
    client=app.state.client
    async def create(snapshot,history,files,token,on_session):
        await app.state.office.call(token,"run_tool",{"tool":"office_generate_qr","arguments":{"content":"甲"}})
        return "已生成二维码。"
    client.office_chat=create
    client.office_plan=AsyncMock(side_effect=AssertionError("do not replay a completed write"))
    assert len(turn(c,conversation(c),"生成二维码")["files"])==1
    client.office_plan.assert_not_awaited()
    monkeypatch.setitem(configuration()["code_execution"],"enabled",False)
    assert not SANDBOX_TOOLS.keys() & {item["id"] for item in c.get("/api/v1/tools").json()["items"]}
    client.office_chat=AsyncMock(return_value="未找到工具。")
    client.office_plan=AsyncMock(return_value=act("run_python",code="print(1)"))
    res=c.post("/api/v1/conversations/"+conversation(c)+"/messages",headers=headers(c),json={"content":"运行计算"})
    run=wait_execution(c,res.json()["id"])
    assert run["status"]=="failed" and not run["files"] and "关闭" in run["error"]
