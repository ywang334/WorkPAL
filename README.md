# WorkPAL

WorkPAL 将多轮对话、文件处理、智能体、技能和办公工具集成在一个工作台中。系统优先调用现有工具，也支持在隔离的 Python 环境中处理自定义任务。

[工作台说明](docs/工作台说明.md) · [配置模板](workpal.example.json) · [增量升级](deploy/update/README.md)

## 从源码开始

仓库包含前后端源码、测试、依赖锁文件和打包脚本。现场配置、数据库、离线安装包和第三方运行时二进制文件单独保存。首次检出后，在项目根目录准备本地配置，再构建网页。

```sh
cp -n workpal.example.json workpal.json
cd apps/dashboard
npm ci
npm run build
cd ../..
```

运行完整服务需要与源码同版本的 Linux x86-64 离线包提供 Python、OpenCode、沙箱和配套资源。已有该包时，在干净的源码目录中执行下列命令，按下文配置模型后使用 `./run serve` 启动。首次使用需先执行 `./run init-admin`。

```sh
tar -xzf /path/to/WorkPAL-linux-amd64.tar.gz --strip-components=1 WorkPAL/runtime WorkPAL/bin/opencode
```

版本和校验值见 [OpenCode 来源](bin/upstream.json)。隔离执行组件的构建方法见 [构建说明](runtime/sandbox/sources/BUILD.txt)。已有完整离线部署包时可直接按下文安装。

## 离线部署

服务器需要 Linux x86-64、支持 AVX2 的 CPU 和 glibc 2.28 或更高版本。包内带有 OpenCode、Python、前端网页、办公工具、RAR 解压库和中文制图字体。模型推理由本机或内网已有的 OpenAI 兼容服务提供，办公智能体需要端点支持工具调用，识图需要端点支持图片输入。

## 1. 解压

使用将来运行服务的 Linux 用户，在压缩包所在目录执行。以下以首次安装到 `~/WorkPAL` 为例，请使用空的安装目录。

```sh
tar -xzf WorkPAL-linux-amd64.tar.gz -C "$HOME"
cd ~/WorkPAL
```

## 2. 配置内网访问和模型

所有站点参数都在解压目录的 **`workpal.json`**。假设应用服务器为 `192.168.10.20`，浏览器在 `192.168.10.0/24`，在现有 `server` 分区修改下列三项。请替换为现场地址。

| 字段 | 示例值 | 含义 |
| --- | --- | --- |
| `server.host` | `"0.0.0.0"` | 监听服务器网卡和本机回环，供浏览器及内部工具访问 |
| `server.public_origin` | `"http://192.168.10.20:18765"` | 用户在浏览器输入的完整站点地址，末尾不加斜杠 |
| `server.allowed_cidrs` | `["192.168.10.0/24"]` | 可登录的客户端网段。只允许单台电脑时用 `/32` |

网页端口由 `server.port` 指定，默认 `18765`。服务器有防火墙时，允许上述客户端网段访问这个 TCP 端口。`server.harness_port` 默认 `14765`，供本机 OpenCode 使用。仅在服务器本机访问时可保留包内网络默认值。

下例是 **`models` 分区的值**。把 `base_url` 换成服务器实际能访问的模型 API 根地址，把 `model` 换成推理服务发布的模型名，并填写该端点的密钥。免鉴权的本地端点可用非空占位值 `local`。

```json
{
  "default": "glm-5-3-flash",
  "services": [
    {
      "id": "glm-5-3-flash",
      "name": "GLM-5.3-Flash",
      "mode": "local",
      "base_url": "http://192.168.10.30:8000/v1",
      "model": "glm-5.3-flash",
      "api_key": "local",
      "context_tokens": 262144,
      "output_tokens": 65536,
      "vision": true,
      "effort_field": "reasoningEffort",
      "probe_inference": false
    }
  ]
}
```

- `context_tokens` 和 `output_tokens` 按端点能力填写，均须至少 8192，输出上限不能超过上下文。纯文本模型设 `vision: false`。示例中的 `effort_field` 用于三档思考强度，固定强度的端点可删除该字段。
- 添加模型时，在 `services` 数组里再加一项，使用不同的 `id`。`default` 填默认项的 `id`。登录后可在页面的「模型服务」中切换。

## 3. 启动

在 `~/WorkPAL` 执行。首次安装先按提示创建管理员，密码至少 10 位。

```sh
./run init-admin
./run serve
```

浏览器打开配置的 `server.public_origin`，登录并发送一句问候即可确认模型接通。前台运行时用 Ctrl+C 停止。

长期运行可使用包内的 systemd 用户服务。先停止前台进程，再执行以下命令。若安装在 `~/WorkPAL` 以外的目录，请先修改 `deploy/workpal.service` 中的两个路径。

```sh
install -Dm644 deploy/workpal.service ~/.config/systemd/user/workpal.service
systemctl --user daemon-reload
systemctl --user enable --now workpal.service
```

如需开机后在无人登录时运行，由管理员为该运行账号启用 `loginctl enable-linger 用户名`。修改配置后用 `systemctl --user restart workpal` 重启，日志用 `journalctl --user -u workpal -n 50` 查看。前台方式则停止进程并重新执行 `./run serve`。

## 4. 自定义文件处理和计算

办公助手优先用专用工具。需要自定义处理时，模型可编写并运行 Python。每次运行使用独立临时目录，只读挂载所选附件，生成文件由平台提供下载。运行环境不联网，不能临时安装软件或启动子进程。

| 使用场景 | 离线组件举例 |
|---|---|
| 表格、数据库、报表 | pandas、openpyxl、Calamine、DuckDB、SQLite、ReportLab |
| 文档与中文 | python-docx、docxtpl、python-pptx、OpenCC、jieba、拼音和模糊匹配 |
| 图片、条码、音频 | OpenCV、Pillow、ZXing、QR Code、SoundFile |
| 图表、统计、机器学习 | Matplotlib、Plotly、SciPy、statsmodels、scikit-learn |
| 数学、工程、地理 | SymPy、Pint、PyWavelets、python-control、ezdxf、Shapely、pyproj |

扩展库清单见 `runtime/sandbox/addons.lock`，基础库清单见 `runtime/sandbox/requirements.lock` 和 `requirements.lock`。工具中心可直接执行固定操作。模型只返回文字而未完成工具操作时，办公后端可重新请求结构化操作。该方式要求模型能遵守 JSON 格式指令。

服务器须允许运行账号使用非特权用户命名空间和 seccomp。运行 `./run check-code` 可实测隔离环境、Excel 和中文绘图。检查失败时不会直接在宿主机执行模型代码，其他办公工具仍可使用。

`workpal.json` 的 `code_execution.enabled` 可关闭代码执行。每次默认最多 300 秒、4 GiB 进程地址空间、2 GiB 临时空间，输出合计 1 GiB、最多 512 个文件。单文件大小沿用 `chat.file_bytes`。代码跨轮使用文件时，需保留当前对话。

工具自动选择参数位于 `office_limits`。`tool_suggestions` 为每轮优先提供的工具数，默认 5，其他工具仍可检索。`recovery_steps` 为未完成调用时的恢复步数，默认 4。

## 参数按模块查找

| 要调整的内容 | `workpal.json` 分区 | 常用字段 |
| --- | --- | --- |
| 站点地址、端口、访问网段 | `server` | `host`、`port`、`public_origin`、`allowed_cidrs`。额外的访问地址填入 `origin_aliases` |
| 模型连接、视觉、默认模型 | `models` | `default` 及 `services[]` 各项中的 `base_url`、`model`、`api_key`、`vision` |
| 聊天、上传与执行时限 | `chat` | `file_bytes`、`attachments`、`history_messages`、`task_seconds`、`tool_seconds`、`pdf_seconds` |
| 代码执行 | `code_execution` | `enabled`、`seconds`、`memory_bytes`、`scratch_bytes`、`output_bytes`、`output_files`、`console_bytes`、`source_chars`、`concurrency` |
| 办公工具、图片、转换核验 | `office_limits` | `table_rows`、`pdf_pages`、`visual_batch`、`review_chars`、`review_seconds` |
| 归档展开量、文件数、旧中文文件名 | `office_limits`、`archives` | 前者的 `expanded_bytes`、`archive_files`，后者的 `legacy_encoding` 默认 `gb18030` |
| 工程工作流输入、并发和时限 | `workflows` | `source_bytes`、`detail_concurrency`、`model_seconds` |
| 数据、任务和资源目录 | `paths` | `state`、`harness`、`catalog`、`binary` |
| 出站代理与直连地址 | `network` | `http_proxy`、`https_proxy`、`no_proxy` |

`*_bytes` 以字节计，`*_seconds` 以秒计。默认布局下，停服备份 `workpal.json` 和整个 `var/` 即可保留站点配置、账号、对话和任务文件。自定义的数据目录也需一并备份。
