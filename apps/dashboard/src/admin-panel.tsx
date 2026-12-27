import { useCallback, useEffect, useRef, useState } from "react";
import { workpalApi, fileSize, type User } from "./workpal-api";
import { Icon } from "./workpal-chat";
import "./admin.css";

type Limits = { concurrency: number | null; storage_gb: number | null };
type Group = Limits & { id: string; name: string };
type Member = User &
  Limits & {
    group_id: string | null;
    logged_in: boolean;
    used_bytes: number;
    occupied: number;
    effective_concurrency: number;
    effective_storage_gb: number;
    tokens: number;
    conversation_count: number;
  };
type Task = {
  id: string;
  source: "chat" | "lychee";
  owner_id: string;
  created_at: string;
  status: "queued" | "paused" | "running" | "stopping";
  holds_slot?: boolean;
};
type Code = {
  id: string;
  suffix: string;
  status: "used" | "available" | "expired" | "revoked";
  group_id: string | null;
  expires: string;
  used_by: string | null;
};
type Overview = {
  users: Member[];
  groups: Group[];
  defaults: Limits;
  tasks: Task[];
  invitations: Code[];
};
type View = "成员" | "分组" | "注册码" | "任务";
type Dialog =
  | { kind: "member" | "password" | "toggle" | "usage"; user: Member }
  | { kind: "group"; group?: Group }
  | { kind: "delete"; group: Group }
  | { kind: "move" | "generate" }
  | { kind: "codes"; codes: string[] }
  | { kind: "revoke"; code: Code }
  | { kind: "cancel"; task: Task };
const source = { chat: "普通聊天", lychee: "LycheeRAG" };
const labels = {
  used: "已使用",
  available: "可使用",
  expired: "已过期",
  revoked: "已撤销",
  queued: "排队中",
  paused: "已暂停",
  running: "运行中",
  stopping: "正在停止",
};
const format = (n: number) => n.toLocaleString("zh-CN");
const time = (t: string) => new Date(t).toLocaleString("zh-CN", { hour12: false });

function History({ user }: { user: Member }) {
  const [rows, setRows] = useState<{ day: string; source: Task["source"]; tokens: number }[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    workpalApi<typeof rows>("/admin/users/" + user.id + "/usage")
      .then(setRows)
      .catch((e) => setError(e.message));
  }, [user.id]);
  return (
    <>
      <h3>{user.display_name} 的用量</h3>
      <div className="adm-total">
        {format(user.tokens)} <small>Token</small>
      </div>
      <p>
        普通聊天 {user.conversation_count} 个会话 · 个人空间 {fileSize(user.used_bytes)}
      </p>
      <div className="adm-days">
        {rows?.map((r) => (
          <div key={r.day + r.source}>
            <span>{r.day}</span>
            <span>{source[r.source]}</span>
            <b>{format(r.tokens)}</b>
          </div>
        ))}
        {error || (!rows ? "正在读取…" : rows.length === 0 ? "暂无用量记录" : "")}
      </div>
      <p>按 UTC 日期统计普通聊天与 LycheeRAG 已上报的 Token。已清理且未留存计数的历史无法补算。</p>
    </>
  );
}

export function AdminPanel({
  currentUser,
  openAccount,
}: {
  currentUser: string;
  openAccount: () => void;
}) {
  const [data, setData] = useState<Overview>(),
    [tab, setTab] = useState<View>("成员");
  const [search, setSearch] = useState(""),
    [filter, setFilter] = useState("*"),
    [selected, setSelected] = useState<string[]>([]);
  const [dialog, setDialog] = useState<Dialog | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [notice, setNotice] = useState("");
  const [choice, setChoice] = useState(""),
    [copied, setCopied] = useState(false);
  const modal = useRef<HTMLDialogElement>(null),
    serial = useRef(0);
  const reload = useCallback(async () => {
    const n = ++serial.current;
    try {
      const fresh = await workpalApi<Overview>("/admin/overview");
      if (n === serial.current) {
        setData(fresh);
        setError("");
      }
    } catch (e) {
      if (n === serial.current) setError((e as Error).message);
    }
  }, []);
  useEffect(() => {
    if (dialog || busy) return;
    void reload();
    const timer = setInterval(() => {
      if (!document.hidden) void reload();
    }, 10000);
    return () => {
      clearInterval(timer);
      serial.current++;
    };
  }, [dialog, busy, reload]);
  useEffect(() => {
    if (dialog && !modal.current?.open) modal.current?.showModal();
  }, [dialog]);
  useEffect(() => {
    if (notice) {
      const t = setTimeout(() => setNotice(""), 3600);
      return () => clearTimeout(t);
    }
  }, [notice]);
  const changeTab = (next: View) => {
    setTab(next);
    setFilter("*");
    setSearch("");
    setSelected([]);
  };
  function show(d: Dialog | null) {
    setError("");
    setCopied(false);
    setChoice(d?.kind === "member" ? d.user.group_id || "" : filter === "*" ? "" : filter);
    setDialog(d);
  }
  async function save(path: string, body: unknown = {}, method = "POST") {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const result = await workpalApi<{ codes?: string[] }>("/admin/" + path, body, method);
      if (result.codes) {
        changeTab("注册码");
        show({ kind: "codes", codes: result.codes });
      } else {
        show(null);
        setSelected([]);
        setNotice("已保存");
      }
      await reload();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  if (!data)
    return (
      <section className="lib-page">
        <p role="status">{error || "正在读取管理中心…"}</p>
        {error && <button onClick={reload}>重试</button>}
      </section>
    );
  const { users, groups, defaults, tasks, invitations } = data;
  const member = (id: string) => users.find((u) => u.id === id);
  const group = (id: string | null) => groups.find((g) => g.id === id);
  const visible = users.filter(
    (u) =>
      (filter === "*" || (u.group_id || "") === filter) &&
      (u.display_name + " " + u.username).toLowerCase().includes(search.trim().toLowerCase()),
  );
  const options = (
    <>
      <option value="">未分组</option>
      {groups.map((g) => (
        <option value={g.id} key={g.id}>
          {g.name}
        </option>
      ))}
    </>
  );
  const groupField = (
    <label>
      所属分组
      <select value={choice} onChange={(e) => setChoice(e.target.value)}>
        {options}
      </select>
    </label>
  );
  function limits(settings?: Limits, parent?: Limits) {
    return (
      <>
        <div className="adm-fields">
          <label>
            每人并发数
            <input
              type="number"
              name="concurrency"
              min="1"
              max="100000"
              defaultValue={settings?.concurrency ?? ""}
              placeholder={"继承 " + (parent?.concurrency ?? defaults.concurrency)}
            />
          </label>
          <label>
            个人空间 (GB)
            <input
              type="number"
              name="storage_gb"
              min="1"
              max="1000000"
              defaultValue={settings?.storage_gb ?? ""}
              placeholder={"继承 " + (parent?.storage_gb ?? defaults.storage_gb)}
            />
          </label>
        </div>
        <p>
          留空时继承上一级。个人设置优先于分组，分组优先于系统默认值。下调额度不删除文件或中断已有任务。
        </p>
      </>
    );
  }
  const act = (t: Task, action: string) => save("tasks/" + t.id, { source: t.source, action });
  function submit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!dialog || busy) return;
    const form = new FormData(e.currentTarget);
    const policy = {
      concurrency: Number(form.get("concurrency")) || null,
      storage_gb: Number(form.get("storage_gb")) || null,
    };
    switch (dialog.kind) {
      case "generate":
        return save("invitations", {
          group_id: choice || null,
          count: Number(form.get("count")),
          days: Number(form.get("days")),
        });
      case "member":
        return save(
          "users/" + dialog.user.id + "/policy",
          { ...policy, group_id: choice || null },
          "PUT",
        );
      case "password":
        return save("users/" + dialog.user.id, { password: form.get("password") }, "PATCH");
      case "toggle":
        return save("users/" + dialog.user.id, { disabled: !dialog.user.disabled }, "PATCH");
      case "group":
        return save(
          dialog.group ? "groups/" + dialog.group.id : "groups",
          { ...policy, name: form.get("name") },
          dialog.group ? "PUT" : "POST",
        );
      case "delete":
        return save("groups/" + dialog.group.id, undefined, "DELETE");
      case "move":
        return save("membership", { members: selected, group_id: choice || null }, "PUT");
      case "cancel":
        return act(dialog.task, "cancel");
      case "revoke":
        return save("invitations/" + dialog.code.id, undefined, "DELETE");
      default:
        show(null);
    }
  }
  const dangerous =
    dialog &&
    (dialog.kind === "delete" ||
      dialog.kind === "cancel" ||
      dialog.kind === "revoke" ||
      (dialog.kind === "toggle" && !dialog.user.disabled));
  const info = dialog?.kind === "usage" || dialog?.kind === "codes";
  const summary = [
    ["成员总数", users.length, "members"],
    ["已登录", users.filter((u) => u.logged_in).length, "account"],
    ["运行中", tasks.filter((t) => t.status === "running").length, "stack"],
    ["累计 Token", users.reduce((s, u) => s + u.tokens, 0), "history"],
  ] as const;
  return (
    <section className="adm lib-page">
      <header className="lib-title">
        <h2>管理中心</h2>
        <button className="solid" onClick={() => show({ kind: "generate" })}>
          <Icon name="plus" />
          生成注册码
        </button>
      </header>
      <div className="adm-stats">
        {summary.map(([label, value, icon]) => (
          <div
            key={label}
            title={
              label === "已登录"
                ? "仍有有效登录凭证的成员"
                : label === "累计 Token"
                  ? "普通聊天和 LycheeRAG 已记录用量"
                  : undefined
            }
          >
            <span>
              <Icon name={icon} />
              {label}
            </span>
            <b>{format(value)}</b>
          </div>
        ))}
      </div>
      <div className="adm-nav">
        <nav aria-label="管理功能">
          {(["成员", "分组", "注册码", "任务"] as const).map((v) => (
            <button key={v} aria-pressed={v === tab} onClick={() => changeTab(v)}>
              {v}
              {v === "任务" && tasks.length > 0 && <small>{tasks.length}</small>}
            </button>
          ))}
        </nav>
        <button aria-label="刷新数据" title="每 10 秒自动更新" onClick={reload}>
          <Icon name="history" />
        </button>
      </div>
      {!dialog && error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {notice && (
        <span role="status" className="adm-notice">
          {notice}
        </span>
      )}
      {tab === "成员" && (
        <>
          <div className="adm-toolbar">
            <label className="lib-search">
              <Icon name="search" />
              <input
                type="search"
                aria-label="搜索成员"
                placeholder="搜索姓名或用户名"
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value);
                  setSelected([]);
                }}
              />
            </label>
            <select
              aria-label="按分组筛选"
              value={filter}
              onChange={(e) => {
                setFilter(e.target.value);
                setSelected([]);
              }}
            >
              <option value="*">所有分组</option>
              {options}
            </select>
            {selected.length > 0 && (
              <button className="outline" onClick={() => show({ kind: "move" })}>
                移动 {selected.length} 人
              </button>
            )}
          </div>
          <div className="adm-member adm-head">
            <input
              type="checkbox"
              aria-label="选择全部可见成员"
              checked={!!visible.length && selected.length === visible.length}
              onChange={(e) => setSelected(e.target.checked ? visible.map((u) => u.id) : [])}
            />
            <span>成员</span>
            <span>分组</span>
            <span>并发占用</span>
            <span>个人空间</span>
            <span>累计 Token</span>
            <span />
          </div>
          {visible.map((u) => (
            <div className="adm-member" key={u.id}>
              <input
                type="checkbox"
                aria-label={"选择 " + u.username}
                checked={selected.includes(u.id)}
                onChange={(e) =>
                  setSelected(e.target.checked ? [...selected, u.id] : selected.filter((x) => x !== u.id))
                }
              />
              <div className="adm-person">
                <span className="of-avatar">{Array.from(u.display_name)[0]}</span>
                <div>
                  <strong>{u.display_name}</strong>
                  <small>
                    {u.username}
                    {u.is_admin ? " · 管理员" : ""}
                  </small>
                </div>
              </div>
              <span className="adm-group">{group(u.group_id)?.name || "未分组"}</span>
              <span className="adm-limit">
                {u.occupied} / {u.effective_concurrency}
              </span>
              <div className="adm-storage">
                {fileSize(u.used_bytes)} / {u.effective_storage_gb} GB
                <meter
                  value={Math.min(u.used_bytes, u.effective_storage_gb * 1024 ** 3)}
                  max={u.effective_storage_gb * 1024 ** 3}
                />
              </div>
              <button
                className="adm-tokens"
                title="查看用量明细"
                aria-label={"查看 " + u.username + " 的用量"}
                onClick={() => show({ kind: "usage", user: u })}
              >
                {format(u.tokens)}
              </button>
              <button className="outline" onClick={() => show({ kind: "member", user: u })}>
                管理
              </button>
              <small className={"adm-state " + (u.disabled ? "bad" : u.logged_in ? "good" : "")}>
                {u.disabled
                  ? "已停用"
                  : u.must_change_password
                    ? "待修改密码"
                    : u.logged_in
                      ? "已登录"
                      : "未登录"}
              </small>
            </div>
          ))}
          {!visible.length && <p className="adm-empty">没有找到匹配的成员</p>}
        </>
      )}
      {tab === "分组" && (
        <>
          <div className="adm-toolbar">
            <p>
              系统默认每人并发 {defaults.concurrency}，个人空间 {defaults.storage_gb} GB
            </p>
            <button className="outline" onClick={() => show({ kind: "group" })}>
              <Icon name="plus" />
              新建分组
            </button>
          </div>
          {groups.map((g) => (
            <div key={g.id} className="adm-row">
              <div>
                <strong>{g.name}</strong>
                <small>{users.filter((u) => u.group_id === g.id).length} 名成员</small>
              </div>
              <span>
                每人并发 {g.concurrency ?? defaults.concurrency} · {g.storage_gb ?? defaults.storage_gb}{" "}
                GB
              </span>
              <div>
                <button
                  onClick={() => {
                    changeTab("成员");
                    setFilter(g.id);
                  }}
                >
                  查看成员
                </button>
                <button onClick={() => show({ kind: "group", group: g })}>编辑</button>
                <button aria-label={"删除 " + g.name} onClick={() => show({ kind: "delete", group: g })}>
                  <Icon name="trash" />
                </button>
              </div>
            </div>
          ))}
          {!groups.length && <p className="adm-empty">创建分组后，可以批量分配成员和设置额度。</p>}
        </>
      )}
      {tab === "注册码" && (
        <>
          <p className="adm-hint">每个注册码限一人使用，完整内容仅在生成时显示。</p>
          {invitations.map((i) => (
            <div key={i.id} className="adm-row">
              <div>
                <strong>•••• {i.suffix}</strong>
                <small>{group(i.group_id)?.name || "未分组"}</small>
              </div>
              <span>
                {i.used_by ? "注册账号 " + member(i.used_by)?.username : "到期 " + time(i.expires)}
              </span>
              <div>
                <span className={"adm-state " + (i.status === "available" ? "good" : "")}>
                  {labels[i.status]}
                </span>
                {i.status === "available" && (
                  <button onClick={() => show({ kind: "revoke", code: i })}>撤销</button>
                )}
              </div>
            </div>
          ))}
          {!invitations.length && <p className="adm-empty">尚未生成注册码</p>}
        </>
      )}
      {tab === "任务" && (
        <>
          <p className="adm-hint">普通聊天暂停时保留工作环境和并发名额。LycheeRAG 从已保存的进度恢复。</p>
          {tasks.map((t) => (
            <div key={t.id} className="adm-row">
              <div>
                <strong>
                  {member(t.owner_id)?.display_name} · {source[t.source]}
                </strong>
                <small>
                  {member(t.owner_id)?.username} · {time(t.created_at)} · {t.id.slice(0, 8)}
                </small>
              </div>
              <span className={"adm-state " + (t.status === "running" ? "good" : "")}>
                {labels[t.status]}
              </span>
              <div>
                {t.status !== "stopping" && (
                  <>
                    <button
                      className="outline"
                      disabled={busy}
                      onClick={() => act(t, t.status === "paused" ? "resume" : "pause")}
                    >
                      {t.status === "paused" ? "恢复" : "暂停"}
                    </button>
                    <button
                      className="bad"
                      disabled={busy}
                      onClick={() => show({ kind: "cancel", task: t })}
                    >
                      终止
                    </button>
                  </>
                )}
              </div>
            </div>
          ))}
          {!tasks.length && <p className="adm-empty">当前没有进行中的聊天或研究任务</p>}
        </>
      )}
      {dialog && (
        <dialog
          ref={modal}
          className="of-modal adm-modal"
          aria-label="管理操作"
          onCancel={(e) => {
            e.preventDefault();
            if (!busy) show(null);
          }}
        >
          <form onSubmit={submit}>
            {dialog.kind === "member" && (
              <>
                <h3>管理 {dialog.user.display_name}</h3>
                {groupField}
                {limits(dialog.user, group(choice))}
                <div className="adm-account">
                  <button
                    type="button"
                    onClick={() =>
                      dialog.user.id === currentUser
                        ? openAccount()
                        : show({ kind: "password", user: dialog.user })
                    }
                  >
                    {dialog.user.id === currentUser ? "修改密码" : "重置密码"}
                  </button>
                  {!dialog.user.is_admin && (
                    <button
                      type="button"
                      className={dialog.user.disabled ? "" : "bad"}
                      onClick={() => show({ kind: "toggle", user: dialog.user })}
                    >
                      {dialog.user.disabled ? "启用账号" : "停用账号"}
                    </button>
                  )}
                </div>
              </>
            )}
            {dialog.kind === "group" && (
              <>
                <h3>{dialog.group ? "编辑分组" : "新建分组"}</h3>
                <label>
                  组名
                  <input
                    name="name"
                    defaultValue={dialog.group?.name}
                    maxLength={80}
                    required
                    placeholder="输入组名"
                  />
                </label>
                {limits(dialog.group)}
              </>
            )}
            {dialog.kind === "move" && (
              <>
                <h3>移动 {selected.length} 名成员</h3>
                {groupField}
                <p>成员已有的个人额度保持不变。</p>
              </>
            )}
            {dialog.kind === "generate" && (
              <>
                <h3>生成注册码</h3>
                {groupField}
                <div className="adm-fields">
                  <label>
                    生成数量
                    <input type="number" name="count" min="1" max="100" defaultValue="1" required />
                  </label>
                  <label>
                    有效天数
                    <input type="number" name="days" min="1" max="365" defaultValue="7" required />
                  </label>
                </div>
                <p>注册成功后自动加入所选分组，每个码仅可使用一次。</p>
              </>
            )}
            {dialog.kind === "codes" && (
              <>
                <h3>已生成 {dialog.codes.length} 个注册码</h3>
                <p>关闭后只能查看尾号，请先复制保存。</p>
                <textarea
                  readOnly
                  aria-label="新注册码"
                  onFocus={(e) => e.target.select()}
                  rows={Math.min(dialog.codes.length + 1, 10)}
                  value={dialog.codes.join("\n")}
                />
                <button
                  type="button"
                  onClick={async () => {
                    const field = modal.current?.querySelector("textarea");
                    field?.focus();
                    field?.select();
                    try {
                      if (navigator.clipboard)
                        await navigator.clipboard.writeText(dialog.codes.join("\n"));
                      else if (!document.execCommand("copy")) throw new Error();
                      setCopied(true);
                    } catch {
                      setError("请选中注册码后按 Ctrl+C 复制");
                    }
                  }}
                >
                  <Icon name="copy" />
                  {copied ? "已复制" : "复制全部"}
                </button>
              </>
            )}
            {dialog.kind === "usage" && <History user={dialog.user} />}
            {dialog.kind === "password" && (
              <>
                <h3>重置 {dialog.user.display_name} 的密码</h3>
                <label>
                  临时密码
                  <input
                    required
                    name="password"
                    type="password"
                    minLength={10}
                    maxLength={128}
                    autoComplete="new-password"
                    placeholder="至少 10 个字符"
                  />
                </label>
                <p>该成员将退出登录，下次登录时需要设置新密码。</p>
              </>
            )}
            {dialog.kind === "toggle" && (
              <>
                <h3>
                  {dialog.user.disabled ? "启用" : "停用"} {dialog.user.username} 的账号？
                </h3>
                <p>
                  {dialog.user.disabled
                    ? "该成员可以重新登录。"
                    : "立即注销所有登录，终止聊天及研究任务。保留已有会话和文件。"}
                </p>
              </>
            )}
            {dialog.kind === "delete" && (
              <>
                <h3>删除分组「{dialog.group.name}」？</h3>
                <p>请先移出组内成员并撤销未使用的有效注册码。</p>
              </>
            )}
            {dialog.kind === "cancel" && (
              <>
                <h3>终止 {member(dialog.task.owner_id)?.username} 的任务？</h3>
                <p>
                  {source[dialog.task.source]} · {time(dialog.task.created_at)}
                  。本次执行将结束，未保存的进度可能丢失。
                </p>
              </>
            )}
            {dialog.kind === "revoke" && <h3>撤销尾号 {dialog.code.suffix} 的注册码？</h3>}
            {error && (
              <p className="error" role="alert">
                {error}
              </p>
            )}
            <div className="of-actions">
              {!info && (
                <button type="button" disabled={busy} onClick={() => show(null)}>
                  取消
                </button>
              )}
              <button disabled={busy} className={dangerous ? "of-danger" : "solid"}>
                {busy
                  ? "保存中…"
                  : info
                    ? "完成"
                    : dialog.kind === "generate"
                      ? "生成"
                      : dialog.kind === "password"
                        ? "确认重置"
                        : dangerous
                          ? "确认操作"
                          : dialog.kind === "toggle"
                            ? "确认启用"
                            : "保存"}
              </button>
            </div>
          </form>
        </dialog>
      )}
    </section>
  );
}
