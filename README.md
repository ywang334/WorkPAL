# WorkPAL

WorkPAL 是面向内网的多用户智能体工作台。用户可以在对话中分析数据、处理文档、运行代码，并在个人空间中按会话管理文件。管理员可按组分发注册码、设置并发与存储额度、查看用量并管理运行中的任务。

[工作台使用说明](docs/工作台说明.md) · [架构与配置](docs/架构.md) · [离线部署](docs/离线部署.md) · [离线依赖](docs/离线依赖.md)

## 系统架构

WorkPAL 负责用户、权限、任务调度和文件交付。OpenCode 在独立沙箱中运行，管理模型上下文，按任务加载 Skill，并执行模型选择的工具。下面是一次通用对话的数据流。

```mermaid
flowchart TB
    UI["浏览器"] <-->|消息与实时进度| Web["WorkPAL Web"]
    Web <-->|读写| Store[("账号、会话与文件")]
    Web <-->|调度与交付| OC
    Web <-->|资料检索与研究会话| RAG["LycheeRAG"]
    RAG <-->|研究请求| Model["模型服务"]
    subgraph Sandbox["会话沙箱"]
        OC["OpenCode"] -->|按需读取| Skills["文档处理、批量任务与 Skill 创建"]
        OC <-->|执行与回读| Tools["命令、代码与文档程序"]
    end
    OC <-->|发起模型请求| Relay["宿主机转发服务"]
    Relay <-->|附加模型凭据| Model
    classDef app fill:#e6f4ef,stroke:#39866f,color:#153c32
    classDef engine fill:#eaf1ff,stroke:#5279bd,color:#183969
    class Web,Relay app
    class OC,Skills,Tools engine
```

### 一轮对话如何执行

1. **接收与调度**　Web 服务校验账号、会话和文件权限。[调度器](apps/orchestrator/chat_scheduler.py)让同一会话中的消息依次执行，不同会话可并行处理。
2. **准备工作区**　[沙箱管理器](packages/adapters/session_sandboxes.py)按账号和会话复用独立工作区。首次使用时通过 Bubblewrap 启动 OpenCode，按需恢复会话快照，将授权附件只读挂载到 `/inputs/<文件 ID>/`。本轮工具共享同一个工作区。
3. **推理与执行**　[模型转发服务](packages/adapters/assistant_relay.py)在宿主侧附加模型密钥。OpenCode 向模型提供工具名称和功能说明，模型通过 `workpal_load_tools` 选择所需工具，后续请求才携带这些工具的完整定义。上传文档时，模型可以直接通过 `skill` 加载 [PDF、Word、Excel 或 PowerPoint 操作说明](catalog/document-skills)。
4. **交付与恢复**　浏览器通过 SSE 接收进度和回复。任务完成后，WorkPAL 核对空间配额，将 `/output` 中的交付物登记到个人空间，保存会话快照。沙箱空闲到期后释放。展开执行记录可查看模型返回的思考文本、阶段回复和工具执行状态。

### 资料库和 Skill

[LycheeRAG](docs/LycheeRAG局域网集成.md) 复用站点账号和网页端口，成员共享资料库，各自管理研究会话。普通聊天支持将对话流程整理成 Skill 草稿，用户可在 Skill 中心审阅、修改并设置发布范围。

### 工程工作流

可选的工程模块使用[常驻 OpenCode 服务](scripts/launch_opencode.py)。WorkPAL 管理需求、策略、硬件、详细设计和软件五个阶段的输入、校验与交付。各阶段按任务使用独立的角色配置，通用对话和工程任务分别管理会话数据。

## 运行与配置

部署环境为 Linux x86-64，需允许 Bubblewrap 创建非特权用户命名空间，并提供兼容 OpenAI Chat Completions 的模型服务。

| 配置文件 | 负责的内容 |
| --- | --- |
| [workpal.json](workpal.example.json) | 访问地址、允许网段、账号存储配额、并发调度和数据目录 |
| [opencode.json](opencode.example.json) | 默认模型、服务地址、API 密钥、上下文与输出上限、视觉能力 |
| [packages/resources.json](packages/resources.json) | 平台资源默认值。需要调整的字段可在 `workpal.json` 同名分区覆盖 |

### 从源码准备

仓库包含源码、测试、配置模板和依赖清单。运行前需按[离线依赖说明](docs/离线依赖.md)准备 `runtime/` 和 [OpenCode 可执行文件](bin/upstream.json)，并构建前端。

```sh
cp -n workpal.example.json workpal.json
cp -n opencode.example.json opencode.json
pnpm --dir apps/lychee-web install --frozen-lockfile
npm --prefix apps/dashboard ci
npm --prefix apps/dashboard run build
```

### 启动站点

完整离线包已包含运行环境、前端和配置文件，可从此处开始。在 `workpal.json` 中填写 `server.public_origin` 和监听地址，在 `opencode.json` 中填写模型服务的 `baseURL`、`apiKey` 和实际模型名。

```sh
./run check-code
./run init-admin
./run serve
```

`init-admin` 仅首次建站时执行。启动后访问 `server.public_origin`，默认地址为 `http://127.0.0.1:18765`。
