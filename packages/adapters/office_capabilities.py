"""Compact offline capability index shared by tool discovery and model requests."""
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

from packages.adapters.office_tools import TOOL_REGISTRY
from packages.workpal import office_limit


# Use the import names the guest actually exposes. Only send relevant notes to the model.
RECIPES = {
    "表格与数据": (
        "Excel XLS XLSX XLSB XLSM ODS CSV TSV Parquet JSONL 合并 统计 缺失值 透视 匹配 清洗 数据库 SQL",
        "import workpal, pandas as pd。workpal.tables(inputs[0]) 返回 {表名: 原始二维行}，保留空列、重复表头。"
        "workpal.save_excel(df,'结果.xlsx') 或传 {表名: DataFrame或含表头的行列表}，带样式并回读。"
        "另有 openpyxl、xlsxwriter、xlrd、xlwt、python_calamine、odf、sqlite3。"
        "Parquet 用 duckdb.connect(config={'threads':1}).execute('SELECT * FROM read_parquet(?)',[inputs[0]]).df()。"
    ),
    "文档与版式": (
        "Word DOCX 模板 套打 RTF PPT PowerPoint 演示文稿 PDF 报表 排版 水印 批注",
        "docx、docxtpl、pptx、striprtf、odf、pypdf、pdfplumber、pypdfium2、reportlab。"
        "只读外部模板，不执行模板表达式或宏。中文字体用 workpal.FONT。扫描件优先使用视觉工具。"
    ),
    "文本与中文": (
        "分词 关键词 拼音 繁体 简体 简繁转换 模糊匹配 去重 文本 正则 词云 编码 GBK",
        "workpal.read_text(inputs[0]) 识别 UTF-8、UTF-16 BOM、GB18030。jieba、jieba.analyse、"
        "pypinyin、regex、rapidfuzz、opencc.OpenCC('t2s')、wordcloud.WordCloud(font_path=workpal.FONT)。"
    ),
    "结构化内容": (
        "JSON XML HTML Markdown YAML TOML 网页 邮件 EML 配置 日历 ICS 农历 日期 时区",
        "bs4.BeautifulSoup、markdownify、markdown_it、yaml.safe_load、tomllib、ijson、defusedxml、"
        "email、icalendar、lunar_python、zoneinfo。只解析本地数据。"
    ),
    "图表与可视化": (
        "画图 绘制 折线图 散点 柱状 饼图 图表 热力图 看板 交互 可视化 绘图 动态",
        "matplotlib.pyplot 和 seaborn 可直接绘中文，plt.savefig('结果.png',dpi=160)。"
        "Plotly 用 fig.write_html('图表.html',include_plotlyjs=True) 生成独立离线网页。"
    ),
    "图像与条码": (
        "图片 照片 扫描 裁剪 旋转 纠偏 拼图 尺寸 压缩 图片对比 条形码 二维码 GIF TIFF",
        "PIL.Image、PIL.ImageOps、cv2、qrcode、barcode、zxingcpp.read_barcodes。"
        "处理图像文字可结合 office_inspect_visual，二维码只解码，不访问链接。"
    ),
    "统计与机器学习": (
        "机器学习 趋势 回归 预测 聚类 分类 异常值 时间序列 概率 相关性 置信区间 拟合",
        "numpy、scipy.stats、statsmodels.api、sklearn。并行参数设 n_jobs=1，不加载外部模型或 pickle。"
    ),
    "数学与工程": (
        "数学 方程 矩阵 积分 插值 优化 运筹 线性规划 单位换算 控制系统 传递函数 仿真 信号处理 频谱 小波",
        "sympy、scipy.optimize、scipy.integrate、scipy.signal、numpy.fft、pywt、control、pint.UnitRegistry()。"
        "MAT 文件用 scipy.io.loadmat，np.load 应设置 allow_pickle=False。"
    ),
    "图与空间数据": (
        "图论 网络 路径 拓扑 地图 坐标 投影 地理 GeoJSON Shapefile CAD DXF 三维 模型 STL OBJ",
        "networkx、shapely、pyproj.Transformer.from_crs(...,always_xy=True)、shapefile、ezdxf、trimesh。"
        "读取分开的 shp/shx/dbf 时显式传对应的 inputs 路径。"
    ),
    "音频处理": (
        "音频 音量 声音 波形 分割 降噪 音轨 采样率 WAV MP3 FLAC OGG",
        "soundfile.read(inputs[0]) 返回数据和采样率，scipy.signal.resample_poly 可重采样，soundfile.write 可写 WAV。无语音识别模型。"
    ),
}


def terms(text):
    # Score unique spans rather than counting repeated words in lengthy requests.
    text = unicodedata.normalize("NFKC", text).casefold()
    words = set(re.findall(r"[a-z0-9]+", text))
    for s in re.findall(r"[\u3400-\u9fff]+", text):
        words.update(s[i:i+2] for i in range(len(s)-1))
    return words


@lru_cache(maxsize=256)
def index(title, description):
    return terms(title), terms(description)


def score(words, title, description):
    names, body = index(title, description)
    return 5 * len(names & words) + len(body & words)


def ranked_tools(query, available, files=()):
    query = query.strip().casefold().removeprefix("office_")
    words = terms(query)
    suffixes = {Path(f["name"]).suffix[1:].casefold() for f in files if f.get("name")}
    matches = []
    for name, (title, description, _) in TOOL_REGISTRY.items():
        if name not in available:
            continue
        if query == name or query == title.casefold():
            return [name]
        title_id = title + " " + name
        weight = score(words, title_id, description)
        if query and (query in title.casefold() or query in name):
            weight += 10
        if query and query in description.casefold():
            weight += 2
        if suffixes:
            weight += 2 * len(suffixes & index(title_id, description)[1])
        if weight or not query:
            matches.append((weight, name))
    return [name for _, name in sorted(matches, key=lambda v: -v[0])]


def suggested_tools(context, available):
    current = context.values
    text = current["current_request"]
    files = current["current_files"] or current["files"][-4:]
    # Very long prompts still have their full contents in the paged context.
    query = text if len(text) <= 4096 else text[:2048] + text[-2048:]
    return ranked_tools(query, available, files)[:office_limit("tool_suggestions")]


def recipes(query, limit=3):
    words = terms(query)
    pairs = [(score(words, k, desc + " " + usage), k)
             for k, (desc, usage) in RECIPES.items()]
    return {k: RECIPES[k][1] for n, k in sorted(pairs, key=lambda v: -v[0])[:limit] if n}


def directory(available):
    return "、".join(name + "=" + value[0] for name, value in TOOL_REGISTRY.items() if name in available)
