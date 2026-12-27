# LycheeRAG 局域网测试

登录 WorkPAL 后，在侧栏点击「LycheeRAG」。可直接打开同一站点的 `/#lychee`。在 LycheeRAG 的「会话」中查看历史问答，WorkPAL 主侧栏沿用进入前的状态，点「新聊天」即可返回。两处会话各自保存。

## 运行范围

- 前端在 `apps/lychee-web`，由 WorkPAL 提供静态资源，保留原有界面。后端在 `lychee_rag`，由 `apps/orchestrator/lychee.py` 挂载到 WorkPAL 的 FastAPI 应用。页面、API 和事件流都走 WorkPAL 的同一浏览器端口。无需运行 LycheeRAG 的 Vite、独立 API 或 MCP 服务。
- 只使用 WorkPAL 登录和 CSRF 令牌。所有登录账号共享 `lychee-corpus/` 下的资料和索引。每个账号的会话、证据、分支和会话工具按 WorkPAL 用户 ID 隔离。项目、来源注册和旧版独立登录接口不对浏览器开放。
- `paths.state` 下的 `lychee/metadata.sqlite` 保存独立历史，`lychee/indexes/` 保存索引。旧站的数据库和会话没有迁入。备份时保留整个 `lychee/` 和 `lychee-corpus/`，先停写再复制。
- 普通模式和快速模式均使用 WorkPAL 的 GLM-5.3-Flash 服务。快速模式关闭模型深度思考，GLM 的整轮时限为 180 秒，包含检索、证据提交和生成回答。向量检索沿用本机的 embedding 服务，浏览器无需访问该端口。

## 添加资料

将资料直接放在 `var/backend/lychee-corpus/` 或其子目录中，例如 `hi.md`、`llm/transformer/qkv.md` 和 `设计资料/控制策略.md`。如果自定义了 `paths.state`，请在该目录下使用 `lychee-corpus/`。当前测试站的模型使用外部 API，只放入允许所有登录账号查看且允许交给该模型处理的测试资料。

后台默认每 15 秒检查一次文件变化，连续两次发现同一变化后自动扫描并更新索引。等文件树显示新文件、索引状态就绪后即可检索。若会话限定了研究范围，先确认该范围包含新文件。需要手动更新时，依次点「扫描资料源」「构建关键词索引」「构建语义索引」。

## 在源码目录重建

以下是局域网配置示例。保留原有 `workpal.json` 其他字段，合并以下设置。

```json
{
  "modules": { "lychee": true },
  "lychee": {
    "model_service": "glm-5-3-flash",
    "embedding_url": "http://127.0.0.1:18081"
  }
}
```

`model_service` 是 WorkPAL 的模型服务 ID。端点、模型名和密钥由 WorkPAL 从 `opencode.json` 加载。若指定的服务已移除，LycheeRAG 会报不可用，避免把资料送到其他模型。要停用入口及 API，将 `modules.lychee` 设为 `false` 再重启 WorkPAL，原有数据会保留。

运行时需包含 `requirements.lock` 里的检索依赖。首次准备测试资料时，在 WorkPAL 根目录执行以下操作。已有资料的站点跳过复制步骤。

```bash
install -d -m 700 var/backend/lychee-corpus
test -e var/backend/lychee-corpus/llm || cp -a "$HOME/LycheeRAG/examples/research_corpus/llm" var/backend/lychee-corpus/
pnpm --dir apps/lychee-web install --frozen-lockfile
npm --prefix apps/dashboard ci
npm --prefix apps/dashboard run build
```

确认没有执行中的任务后重启 WorkPAL。首次启动会注册 `lychee-corpus` 并异步构建索引。此前只注册了 `lychee-corpus/llm` 的测试站会在启动时自动更新扫描根目录，保留原文件 ID 和会话引用，后续启动复用已有索引。

## 验收

1. 登录后从侧栏打开 LycheeRAG，确认文件树根目录为 `lychee-corpus/`，能看到根目录文件和 `llm/` 子目录，关键词和向量检索均有结果。
2. 输入「根据 llm/transformer/qkv.md，Q 是什么的缩写？用一句话回答并引用资料。」检查回答中的 Query 和可点击的原文证据。
3. 返回 WorkPAL，确认最近聊天没有该问答。再进入 LycheeRAG，从「会话」恢复原问题、回答和引用。换账号应看不到该会话。
4. 后端回归用 `runtime/python/bin/python3 -m pytest -q tests/test_lychee.py tests/test_tailnet_gateway.py`。浏览器用 `npm --prefix apps/dashboard run test:browser -- lychee.spec.ts`，浏览器用例采用隔离数据和模拟模型连接状态。
