"""End-to-end office operations with a real sandbox and controlled model responses."""
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from packages.adapters.chat_context import ASSISTANT_TOOLS
from packages.adapters.office_files import ALLOWED, DATA_FORMATS
from tests.workspace import execute_sample, sample_turn
from tests.test_office_conversion_review import conversation, turn
from tests.test_office_platform import headers, upload, wait_execution
from tests.test_office_platform import office as office_fixture
from tests.test_office_python import limits

office = office_fixture


def test_upload_and_discovery():
    src = Path("apps/dashboard/src/workpal-chat.tsx").read_text()
    assert set(re.search('attachmentFormats="([^"]+)"',src)[1].split(",")) == ALLOWED | DATA_FORMATS
    assert set(ASSISTANT_TOOLS) == {
        "load_tools", "read_resource", "inspect_visual", "run_document", "run_python", "run_javascript"
    }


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
    res=await execute_sample(code,[],tmp_path,limits())
    assert len(res.get("products",[]))==4,res


def act(name,**kw):
    return json.dumps({"tool":name,"arguments":kw},ensure_ascii=False)


def test_unrelated_files_are_unavailable_even_for_native_calls(office):
    app, c = office
    other = upload(c, "无关.txt", b"secret")
    async def reply(snapshot, message, files, token, on_session):
        await sample_turn(app.state.chat, token, "run_python", {"code": "print(1)", "file_ids": [other["id"]]})
    app.state.client.chat_turn = reply
    res = c.post(f"/api/v1/conversations/{conversation(c)}/messages", headers=headers(c),
                 json={"content": "读取这个会话里的文件"})
    end = wait_execution(c, res.json()["id"])
    assert end["status"] == "failed" and not end["files"] and "不属于当前任务" in end["error"]


def test_no_execution_of_suggestions_or_instructions_in_answer(office):
    app,c=office
    client=app.state.client
    client.chat_turn=AsyncMock(return_value='没有相应的工具。'+act("run_python",code="open('文件.txt','w').write('x')"))
    session=conversation(c)
    for text in ("只给脚本，不要执行", "如何生成报告？","你好"):
        assert not turn(c,session,text)["files"]


def test_workspace_output(office):
    app,c=office
    client=app.state.client
    async def create(snapshot,message,files,token,on_session):
        await sample_turn(app.state.chat, token, "run_python",{"code":"open('记录.txt','w').write('甲')"})
        return "已生成记录。"
    client.chat_turn=create
    assert len(turn(c,conversation(c),"生成记录")["files"])==1
