# 多组语义任务

根据 Qwen Code 的 batch 工作方式改编，使用 OpenCode 原生 `task`。来源和改动见 [NOTICE](../NOTICE)。

## 划分独立工作

只将需要独立语义判断的材料交给子智能体。先用一个样本厘清标准。需要跨文件比对时，先独立提取可追溯的事实，交由主智能体统一匹配。不要让不同组各自猜测全局结论。

```python
import sys
sys.path.insert(0, "/skills/batch-files/scripts")
from groups import plan
jobs = plan(work="/tmp/review")
```

默认按文件数量分组，优先把较大的文件分散到不同的组。可用 `paths=[...]` 指定目标，按预计文本量调整 `groups`。多个相关文件需要一起判断时，把它们作为一个整体安排。对单份超长材料可先生成分段文本，保留分段与原文件、页码的对应关系。首次规划使用新目录，后续复用已有清单。预览任务到此为止。

## 分派

按当前负载和工作量选择并发数。可以在同一条回复中提交多个独立的 `task`，多组分波执行，避免一次创建与文件数相等的子任务。使用已加载的实际参数定义，通用子智能体可选 `general`。没有可用的子智能体时，由主智能体分组完成同样的判断。

给每组一个独立结果路径。以下为可修改的任务模板，调用前替换组号、标准和字段。

> 读取 /tmp/review/group-1.json，仅处理该组列出的文件。逐份按约定标准提取所需字段，记录证据所在的页码、工作表、行或原文位置。分清缺失、数值 0 和判断不确定。遇到问题记录原因并继续下一份。直接复制清单中的 index 和 source。将结果数组写入 /tmp/review/result-1.json，只写这一组。返回各状态数量和疑点。不要写最终汇总文件。

成功项的 `data` 为非空对象，字段按任务定义。`evidence` 为非空位置说明。每项只返回一条，`SKIPPED` 仅用于有明确排除理由的材料。

```json
[
  {"index":1,"source":"/inputs/a/报告.pdf","status":"SUCCESS","data":{"项目":"甲","数量":0},"evidence":"第 3 页表 2"},
  {"index":3,"source":"/inputs/c/附件.xlsx","status":"FAILED","reason":"文件需要密码"},
  {"index":8,"source":"/inputs/h/说明.docx","status":"SKIPPED","reason":"仅作用户指定的参考模板"}
]
```

## 按原清单收齐

```python
import sys
sys.path.insert(0, "/skills/batch-files/scripts")
from groups import collect
rows, issues = collect("/tmp/review")
retry = [row for row in rows if row["status"] == "FAILED"]
```

结果按输入顺序写至 `results.json`，另见 `issues.json`。检查越组、重复、缺项、路径错配及证据缺失。整组超时或结果损坏时只恢复受影响的组。单项失败时把修正结果按原编号替换回对应组，保留其余项，再执行 `collect`。不要追加重复记录。多数失败原因相同时，先解决共同原因再重试。停止请求后不启动新任务。

核查关键证据是否支持结论。核对成功、失败和跳过三者之和等于目标数，并处理额外记录。合并时维持来源映射，不以文件名去重。汇报失败或跳过的具体原因及可行的解决办法。
