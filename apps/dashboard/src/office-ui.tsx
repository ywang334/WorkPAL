import React, { useCallback, useEffect, useRef, useState } from "react";
import {ResourceLibrary, ResourceProfile} from "./resource-library";
import {
  isTransientReadError,
  officeApi,
  terminal,
  type Agent,
  type Conversation,
  type Execution,
  type OfficeFile,
  type OfficeMessage,
  type Resource,
  type Schema,
  type Tool,
  type User,
} from "./office-api";
import { ResourceEditor } from "./office-editor";
import { ToolWorkspace } from "./office-tools-ui";
import "./office.css";
import { useChatScroll } from "./chat-scroll";
import {Composer, Icon, useDismiss, type Effort} from "./workpal-chat";
import {Transcript} from "./chat-transcript";
import {RecentChats, conversationLabel} from "./recent-chats";
import workpalIcon from "./assets/workpal.png";
import { STWorkspace } from "./st-code";
import { ControlPipeline, PIPELINE_STAGES } from "./pipeline";

const controlAgentsView = "agents/automatic-control";
type View =
  | "home"
  | "agents"
  | typeof controlAgentsView
  | "skills"
  | "tools"
  | "work"
  | "account"
  | "admin"
  | "console"
  | "tuning"
  | "st-code"
  | "pipeline";
function routeView():View {
  const route=location.hash.slice(1);
  if(route===controlAgentsView || route.startsWith(controlAgentsView+"/"))return controlAgentsView;
  const [name,id]=route.split("/");
  if(name==="work")return id?"work":"home";
  if((PIPELINE_STAGES as string[]).includes(name))return "pipeline";
  return ["agents","skills","tools","account","admin","console","tuning","st-code","pipeline"].includes(name)?name as View:"home";
}
const navigation: { id: View; label: string }[] = [
  { id: "agents", label: "智能体中心" },
  { id: "skills", label: "Skill 中心" },
  { id: "tools", label: "工具中心" },
  { id: "console", label: "Monitor 诊断" },
  { id: "tuning", label: "B 回路仿真调优" },
  { id: "st-code", label: "ST 代码优化" },
  { id: "pipeline", label: "自动控制系统开发" },
];
const generalAssistantId = "builtin-agent-general-assistant";
const sidebarMinWidth = 220, sidebarMaxWidth = 420, sidebarDefaultWidth = 272;
const clampSidebarWidth = (width: number) =>
  Math.max(sidebarMinWidth, Math.min(sidebarMaxWidth, width));
function sidebarPreference(key: string) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function Brand() {
  return <strong className="wp-wordmark"><img src={workpalIcon} alt="" width="28" height="28"/>WorkPAL</strong>;
}

function returnToLogin() {
  history.replaceState(null,"",location.pathname);
  location.reload();
}

function AuthForm({
  initialized,
  onAuthenticated,
}: {
  initialized: boolean;
  onAuthenticated: () => void;
}) {
  const [register, setRegister] = useState(false),
    [showPassword, setShowPassword] = useState(false),
    [username, setUsername] = useState(""),
    [name, setName] = useState(""),
    [password, setPassword] = useState(""),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      if (register)
        await officeApi("/auth/register", {
          username,
          password,
          display_name: name,
        });
      await officeApi("/auth/login", { username, password });
      onAuthenticated();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="of-auth">
      <main className="of-auth-main">
        <form onSubmit={submit}>
          <header className="wp-auth-brand"><Brand/></header>
          <h1>{register ? "创建你的账号" : "欢迎回来"}</h1>
          {!initialized && (
            <div className="of-callout">
              平台尚未初始化。请联系管理员先完成初始账号设置。
              <details>
                <summary>管理员设置说明</summary>
                <p>
                  在服务器停服后运行 <code>./run init-admin</code>
                  ，按提示创建管理员，再启动平台。
                </p>
              </details>
            </div>
          )}
          {error && (
            <p className="error" role="alert">
              {error}
            </p>
          )}
          <label>
            用户名
            <input
              required
              autoComplete="username"
              minLength={3}
              maxLength={40}
              pattern="[a-zA-Z0-9][a-zA-Z0-9_.\-]{2,39}"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder={register ? "字母、数字、点、横线或下划线" : "输入用户名"}
            />
          </label>
          {register && (
            <label>
              显示名称
              <input
                required
                maxLength={80}
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="你的姓名或常用称呼"
              />
            </label>
          )}
          <div className="wp-password">
            <label htmlFor="login-password">密码</label>
            <input
              id="login-password"
              required
              type={showPassword?"text":"password"}
              autoComplete={register ? "new-password" : "current-password"}
              minLength={10}
              maxLength={128}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={register ? "至少 10 个字符" : "输入密码"}
            />
            <button type="button" aria-label={showPassword?"隐藏密码":"显示密码"}
              onClick={()=>setShowPassword(!showPassword)}><Icon name={showPassword?"hidden":"eye"}/></button>
          </div>
          <button className="of-primary" disabled={busy || !initialized}>
            {busy ? "请稍候…" : register ? "注册并登录" : "登录"}
          </button>
          <p className="of-auth-switch">
            {register ? "已经有账号？" : "还没有账号？"}{" "}
            <button
              type="button"
              className="of-link"
              disabled={!initialized||busy}
              onClick={() => {
                setRegister((v) => !v);
                setShowPassword(false);
                setPassword("");
                setError("");
              }}
            >
              {register ? "返回登录" : "立即注册"}
            </button>
          </p>
        </form>
      </main>
    </div>
  );
}

function AccountPanel({
  user,
  onChanged,
}: {
  user: User;
  onChanged: () => void;
}) {
  const [current, setCurrent] = useState(""),
    [next, setNext] = useState(""),
    [confirm, setConfirm] = useState(""),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  return (
    <section className="of-account lib-page">
      <header className="lib-title"><h2>账号设置</h2></header>
      <div className="wp-identity">
        <span className="of-avatar">{Array.from(user.display_name)[0]}</span>
        <div><strong>{user.display_name}</strong>
          <small>{user.username} · {user.is_admin ? "管理员" : "部门成员"}</small></div>
      </div>
      {user.must_change_password && (
        <p className="of-callout">
          管理员已重置你的密码。请先设置新密码，再继续使用。
        </p>
      )}
      <form
        onSubmit={async (e) => {
          e.preventDefault();
          setError("");
          if (next !== confirm) {
            setError("两次新密码不一致");
            return;
          }
          setBusy(true);
          try {
            await officeApi("/auth/password", {
              current_password: current,
              new_password: next,
            });
            onChanged();
          } catch (e) {
            setError((e as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        <h3>修改密码</h3>
        {error && (
          <p role="alert" className="error">
            {error}
          </p>
        )}
        <label>
          当前密码
          <input
            type="password"
            required
            autoComplete="current-password"
            value={current}
            onChange={(e) => setCurrent(e.target.value)}
          />
        </label>
        <label>
          新密码
          <input
            type="password"
            required
            autoComplete="new-password"
            minLength={10}
            maxLength={128}
            value={next}
            onChange={(e) => setNext(e.target.value)}
          />
        </label>
        <label>
          确认新密码
          <input
            type="password"
            required
            autoComplete="new-password"
            minLength={10}
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
          />
        </label>
        <button className="of-primary" disabled={busy}>
          修改并重新登录
        </button>
      </form>
    </section>
  );
}

function AdminPanel({currentUser,openAccount}:{currentUser:string;openAccount:()=>void}) {
  const [query,setQuery]=useState("");
  const [saving,setSaving]=useState(false);
  const resetModal=useRef<HTMLDialogElement>(null);
  const [users, setUsers] = useState<User[]>([]),
    [error, setError] = useState(""),
    [target, setTarget] = useState<User | null>(null),
    [password, setPassword] = useState("");
  const refresh = () =>
    officeApi<User[]>("/admin/users")
      .then(setUsers)
      .catch((e) => setError(e.message));
  useEffect(() => {
    void refresh();
  }, []);
  useEffect(()=>{
    if (target) resetModal.current?.showModal();
  },[target]);
  const visible=users.filter(u=>(u.display_name+" "+u.username).toLowerCase().includes(query.trim().toLowerCase()));
  async function change(user: User, body: unknown) {
    if(saving)return;
    setSaving(true);
    setError("");
    try {
      await officeApi("/admin/users/" + user.id, body, "PATCH");
      setTarget(null);
      setPassword("");
      await refresh();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setSaving(false);
    }
  }
  return (
    <section className="wp-admin lib-page">
      <header className="lib-title"><h2>账号管理</h2></header>
      <label className="lib-search"><Icon name="search"/><input type="search" aria-label="搜索成员"
        placeholder="搜索成员名称或用户名" value={query} onChange={e=>setQuery(e.target.value)}/></label>
      {error && !target && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      <ul className="wp-members">
            {visible.map((user) => (
              <li key={user.id}>
                <div className="wp-identity">
                  <span className="of-avatar">{Array.from(user.display_name)[0]}</span>
                  <div><strong>{user.display_name}</strong><small>{user.username}{user.is_admin && " · 管理员"}</small></div>
                </div>
                <span className="wp-member-status">
                  {user.disabled
                    ? "已停用"
                    : user.must_change_password
                      ? "待修改密码"
                      : "正常"}
                </span>
                <div className="lib-actions">
                  {!user.is_admin && (
                    <button disabled={saving}
                      onClick={() =>
                        void change(user, { disabled: !user.disabled })
                      }
                    >
                      {user.disabled ? "启用" : "停用"}
                    </button>
                  )}
                  {user.id===currentUser
                    ? <button onClick={openAccount}>修改密码</button>
                    : <button disabled={saving} onClick={() => {setError("");setPassword("");setTarget(user);}}>重置密码</button>}
                </div>
              </li>
            ))}
      </ul>
      {!visible.length&&query&&<p className="lib-empty" role="status">没有找到匹配的成员</p>}
      {target && (
        <dialog className="of-modal" ref={resetModal} aria-label="重置密码" onCancel={e=>{
          if(saving)e.preventDefault();else {setTarget(null);setPassword("");setError("");}
        }}>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void change(target, { password });
          }}
        >
          <h3>重置 {target.display_name} 的密码</h3>
          <p>重置后会退出当前登录，成员下次登录时需修改密码。</p>
          {error&&<p className="error" role="alert">{error}</p>}
          <label>
            临时密码
            <input
              type="password"
              required
              minLength={10}
              maxLength={128}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
            />
          </label>
          <div className="of-actions">
            <button type="button" disabled={saving} onClick={() => {setTarget(null);setPassword("");setError("");}}>
              取消
            </button>
            <button className="of-primary" disabled={saving}>确认重置</button>
          </div>
        </form>
        </dialog>
      )}
    </section>
  );
}

export function OfficeApp({
  renderLegacy,
}: {
  renderLegacy: (
    view: "console" | "tuning",
    onNavigate: (view: string) => void,
  ) => React.ReactNode;
}) {
  const [sidebarWidth, setSidebarWidth] = useState(() =>
      clampSidebarWidth(Number(sidebarPreference("office-sidebar-width")) || sidebarDefaultWidth),
    ),
    [sidebarCollapsed, setSidebarCollapsed] = useState(() =>
      (matchMedia("(max-width:760px)").matches || sidebarPreference("office-sidebar-collapsed") === "true"),
    ),
    [sidebarResizing, setSidebarResizing] = useState(false);
  const sidebarDrag = useRef<{ pointerId: number; x: number; width: number } | null>(null);
  useEffect(()=>{
    const mobile=matchMedia("(max-width:760px)");
    const sync=()=>setSidebarCollapsed(mobile.matches||sidebarPreference("office-sidebar-collapsed")==="true");
    mobile.addEventListener("change",sync);
    return ()=>mobile.removeEventListener("change",sync);
  },[]);
  useEffect(() => {
    if (sidebarResizing || matchMedia("(max-width:760px)").matches) return;
    try {
      localStorage.setItem("office-sidebar-width", String(sidebarWidth));
      localStorage.setItem("office-sidebar-collapsed", String(sidebarCollapsed));
    } catch {
      // Layout controls remain usable when browser storage is unavailable.
    }
  }, [sidebarWidth, sidebarCollapsed, sidebarResizing]);
  const [auth, setAuth] = useState<Schema["AuthInfo"] | null>(null),
    [view, setView] = useState<View>(routeView);
  const [agents, setAgents] = useState<Resource[]>([]),
    [skills, setSkills] = useState<Resource[]>([]),
    [tools, setTools] = useState<Tool[]>([]),
    [conversations, setConversations] = useState<Conversation[]>([]);
  const [catalogReady,setCatalogReady]=useState(false);
  const routeRevision = useRef(0);
  const [more, setMore] = useState(false), [profileOpen, setProfileOpen] = useState(false);
  const profileMenu = useRef<HTMLDivElement>(null);
  useDismiss(profileMenu,profileOpen,()=>setProfileOpen(false));
  useEffect(()=>{
    if(sidebarCollapsed)return;
    const close=(event:KeyboardEvent)=>{
      if(event.key!=="Escape"||event.defaultPrevented||profileOpen||!matchMedia("(max-width:760px)").matches)return;
      if(document.querySelector("dialog[open], .wp-row-menu"))return;
      setSidebarCollapsed(true);
      requestAnimationFrame(()=>document.querySelector<HTMLButtonElement>(".of-sidebar-toggle")?.focus());
    };
    window.addEventListener("keydown",close);
    return ()=>window.removeEventListener("keydown",close);
  },[sidebarCollapsed,profileOpen]);
  const [selectedTools,setSelectedTools] = useState<string[]>([]);
  const [selectedSkill, setSelectedSkill] = useState<Resource|null>(null);
  const [previousRuns, setPreviousRuns] = useState<Execution[]>([]);
  const [effort, setEffort] = useState<Effort>("medium");
  const [files, setFiles] = useState<OfficeFile[]>([]),
    [error, setError] = useState(""),
    [search, setSearch] = useState(""),
    [filter, setFilter] = useState("all");
  const [editing, setEditing] = useState<{
      kind: "skill" | "agent";
      resource?: Resource;
      initialSkill?: Resource;
    } | null>(null),
    [detail, setDetail] = useState<Resource | null>(null);
  const listScroll = useRef({top:0,id:""});
  function openProfile(r:Resource, replace=false) {
    const base = r.kind==="skill"?"skills":r.category==="automatic-control"?controlAgentsView:"agents";
    if(!replace) listScroll.current={top:document.querySelector(".of-content")?.scrollTop??0,id:r.id};
    history[replace?"replaceState":"pushState"]({catalog:base},"","#"+base+"/"+encodeURIComponent(r.id));
    setView(base); setEditing(null); setDetail(r);
  }
  function closeProfile(){
    history.replaceState(null,"","#"+view); setDetail(null);
    requestAnimationFrame(()=>{const pane=document.querySelector(".of-content");if(pane){
      pane.scrollTop=listScroll.current.top;
      pane.querySelector<HTMLElement>('[data-resource="'+CSS.escape(listScroll.current.id)+'"] button')?.focus({preventScroll:true});
    }});
  }
  useEffect(()=>{
    if(!auth?.user||auth.user.must_change_password)return;
    let generation=0;
    function restore(){
      const match=location.hash.match(/^#(agents\/automatic-control|agents|skills)(?:\/([^/]+))?$/);
      const current=++generation;
      const next=routeView();
      if(next==="admin"&&!auth?.user?.is_admin){void navigate("home");return;}
      changeRoute();
      setError("");setEditing(null);setDetail(null);
      if(!match){
        if(next==="home"){
          if(location.hash && location.hash!=="#home")history.replaceState(null,"","#home");
          setConversation(null);setMessages([]);setPreviousRuns([]);setExecution(null);
          setDraft("");setAttachments([]);setSelectedSkill(null);setSelectedTools([]);
        } else if(next==="work"){
          const id=location.hash.slice(1).split("/")[1];
          void officeApi<Schema["ConversationList"]>("/conversations").then(list=>{
            if(current!==generation || location.hash!=="#work/"+id)return;
            const item=list.items.find(c=>c.id===id);
            if(item)void openTask(item);else void navigate("home");
          }).catch(e=>{if(current===generation)setError(e.message);});
        }
        setView(next);
        return;
      }
      setView(next);
      if(match[2])void officeApi<Resource>("/"+(match[1]==="skills"?"skills":"agents")+"/"+match[2])
        .then(r=>{if(current===generation&&location.hash===match[0])setDetail(r);})
        .catch(e=>{if(current===generation&&location.hash===match[0])setError(e.message);});
    }
    restore();window.addEventListener("hashchange",restore);
    return ()=>{generation++;window.removeEventListener("hashchange",restore);};
  },[auth?.user?.id,auth?.user?.is_admin,auth?.user?.must_change_password]);

  const [resourceToDelete, setResourceToDelete] = useState<Resource | null>(null);
  const [resourceDeleteError, setResourceDeleteError] = useState(""), [resourceDeleting, setResourceDeleting] = useState(false);
  const resourceModal = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if (resourceToDelete && resourceModal.current && !resourceModal.current.open) resourceModal.current.showModal();
  }, [resourceToDelete]);
  const [conversation, setConversation] = useState<Conversation | null>(null),
    [messages, setMessages] = useState<OfficeMessage[]>([]),
    [execution, setExecution] = useState<Execution | null>(null);
  const [uploading,setUploading]=useState("");
  const [chatSaving,setChatSaving]=useState(false);
  const [chatError,setChatError]=useState("");
  const [draft, setDraft] = useState(""),
    [attachments, setAttachments] = useState<OfficeFile[]>([]),
    [busy, setBusy] = useState(false),
    [confirmDelete, setConfirmDelete] = useState<Conversation | null>(null),
    [rename, setRename] = useState<Conversation | null>(null),
    [renameText, setRenameText] = useState("");
  const [modelServices, setModelServices] = useState<Schema["ModelServiceSettings"] | null>(null);
  const [modelBusy, setModelBusy] = useState(false);
  // A slow request on the previous page must not lock the next chat or replace its feedback.
  function changeRoute(pending=false) {
    setBusy(pending);
    setUploading("");
    return ++routeRevision.current;
  }
  const modelReady = modelServices?.items.find((item) => item.id === modelServices.selected)?.ready ?? null;
  const modal = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    if ((rename || confirmDelete) && modal.current && !modal.current.open)
      modal.current.showModal();
  }, [rename, confirmDelete]);
  const chatScroll = useChatScroll(
    conversation?.id ?? null,
    view === "work",
    `${messages.length}:${execution?.events.length}`,
  );
  const mergeFiles = useCallback(
    (incoming: OfficeFile[]) =>
      setFiles((old) => [
        ...old,
        ...incoming.filter((f) => !old.some((o) => o.id === f.id)),
      ]),
    [],
  );
  const refreshAuth = useCallback(
    () =>
      officeApi<Schema["AuthInfo"]>("/auth/me")
        .then((value) => {
          setAuth(value);
          setEffort(value.default_effort);
          if (value.user?.must_change_password) setView("account");
        })
        .catch((e) => setError(e.message)),
    [],
  );
  const refresh = useCallback(async () => {
    const [a, s, t, c] = await Promise.all([
      officeApi<Schema["ResourceList"]>("/agents"),
      officeApi<Schema["ResourceList"]>("/skills"),
      officeApi<Schema["ToolList"]>("/tools"),
      officeApi<Schema["ConversationList"]>("/conversations"),
    ]);
    setAgents(a.items.sort((a, b) => Number(b.id === generalAssistantId) - Number(a.id === generalAssistantId)));
    setSkills(s.items);
    setTools(t.items);
    setConversations(c.items);
    setCatalogReady(true);
    setConversation(old=>old ? c.items.find(item=>item.id===old.id) ?? old : null);
  }, []);
  useEffect(() => {
    void refreshAuth();
    const expired = () => {
      changeRoute();
      setAuth((old) => (old ? { ...old, user: null } : old));
      setConversation(null);
      setDraft("");
      setAttachments([]);
      setSelectedSkill(null);
      setSelectedTools([]);
      setConversations([]);
      setCatalogReady(false);
      setMessages([]);
      setPreviousRuns([]);
      setFiles([]);
      setExecution(null);
      setProfileOpen(false);
      setRename(null);
      setConfirmDelete(null);
      setResourceToDelete(null);
      setModelServices(null);
      setEditing(null);
      setDetail(null);
    };
    window.addEventListener("office-auth-expired", expired);
    return () => window.removeEventListener("office-auth-expired", expired);
  }, [refreshAuth]);
  useEffect(() => {
    if (auth?.user && !auth.user.must_change_password) {
      void refresh()
        .catch((e) => { if (!isTransientReadError(e)) setError(e.message); });
    }
  }, [auth?.user?.id, auth?.user?.must_change_password, refresh]);
  useEffect(() => {
    if (!auth?.user || auth.user.must_change_password || modelBusy) return;
    let alive = true;
    const load = () => officeApi<Schema["ModelServiceSettings"]>("/model-services")
      .then((value) => { if (alive) setModelServices(value); })
      .catch((e) => { if (alive && !isTransientReadError(e)) setError(e.message); });
    void load();
    const timer = window.setInterval(() => void load(), 15000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [auth?.user?.id, auth?.user?.must_change_password, modelBusy]);

  async function selectModelService(id: string) {
    setModelBusy(true);
    try {
      const value = await officeApi<Schema["ModelServiceSettings"]>(
        "/model-services/selection", {schema_version: "1.0", id}, "PUT",
      );
      setModelServices(value);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setModelBusy(false);
    }
  }
  useEffect(() => {
    if (!execution || terminal.has(execution.status)) return;
    let alive = true;
    let reading = false;
    const timer = window.setInterval(() => {
      if (reading) return;
      reading = true;
      officeApi<Execution>("/executions/" + execution.id)
        .then(async (result) => {
          const data = result.conversation_id && terminal.has(result.status)
            ? await officeApi<Schema["OfficeMessages"]>(
                "/conversations/" + result.conversation_id + "/messages",
              )
            : null;
          if (!alive) return;
          if (data) setMessages(data.items);
          mergeFiles(result.files);
          setExecution(result);
        })
        .catch((e) => { if (alive && !isTransientReadError(e)) setError(e.message); })
        .finally(()=>{ reading = false; });
    }, 1000);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [execution?.id, execution?.status, mergeFiles]);
  async function navigate(next: View) {
    const revision=changeRoute();
    if (matchMedia("(max-width:760px)").matches) setSidebarCollapsed(true);
    setProfileOpen(false);
    history.replaceState(null, "", "#" + next);
    if(next==="tools") window.dispatchEvent(new HashChangeEvent("hashchange"));
    if (next === "work" || next === "home") {
      setConversation(null);
      setMessages([]);
      setPreviousRuns([]);
      setExecution(null);
      setDraft("");
      setAttachments([]);
      setSelectedSkill(null);
      setSelectedTools([]);
    }
    setView(next);
    setEditing(null);
    setDetail(null);
    setError("");
    setSearch("");
    setFilter("all");
    if (auth?.user && !auth.user.must_change_password && next !== "pipeline")
      try {
        await refresh();
      } catch (e) {
        if(revision===routeRevision.current)setError((e as Error).message);
      }
  }
  async function openTask(item: Conversation) {
    const revision = changeRoute(true);
    setError("");
    try {
      const [data, runs] = await Promise.all([
        officeApi<Schema["OfficeMessages"]>(
          "/conversations/" + item.id + "/messages",
        ),
        officeApi<Execution[]>("/executions?conversation_id=" + encodeURIComponent(item.id)),
      ]);
      if(revision !== routeRevision.current) return;
      history.replaceState(null, "", "#work/" + item.id);
      setConversation(item);
      if (matchMedia("(max-width:760px)").matches) setSidebarCollapsed(true);
      setMessages(data.items);
      mergeFiles(data.items.flatMap((m) => m.files));
      setPreviousRuns(runs.slice(1));
      setExecution(runs[0] ?? null);
      setView("work");
      setDraft("");
      setAttachments([]);
      setSelectedSkill(null);
      setSelectedTools([]);
      setDetail(null);
      setEditing(null);
    } catch (e) {
      if(revision===routeRevision.current)setError((e as Error).message);
    } finally {
      if(revision===routeRevision.current)setBusy(false);
    }
  }
  async function start(agent: Resource) {
    const revision=changeRoute(true);
    setError("");
    try {
      const item = await officeApi<Conversation>("/conversations", {
        agent_id: agent.id,
        version: agent.published_version,
      });
      await refresh();
      if(revision===routeRevision.current)await openTask(item);
    } catch (e) {
      if(revision===routeRevision.current)setError((e as Error).message);
    } finally {
      if(revision===routeRevision.current)setBusy(false);
    }
  }
  async function upload(selected: FileList | null) {
    const revision = routeRevision.current;
    if (!selected?.length || busy) return;
    if (
      attachments.length + selected.length >
      (auth?.limits.attachments ?? 0)
    ) {
      setError(
        "每次消息最多添加 " + (auth?.limits.attachments ?? 0) + " 个附件",
      );
      return;
    }
    const batch=Array.from(selected);
    const oversized=batch.find(file=>file.size>(auth?.limits.file_bytes??0));
    if(oversized){
      setError("「"+oversized.name+"」超过单个附件大小上限，请压缩后再上传。");
      return;
    }
    setBusy(true);
    setError("");
    try {
      for (const [i,file] of batch.entries()) {
        setUploading("正在上传「"+file.name+"」"+(batch.length>1?" "+(i+1)+" / "+batch.length:""));
        const body = new FormData();
        body.append("file", file);
        const uploaded=await officeApi<OfficeFile>("/files", body);
        if(revision!==routeRevision.current)return;
        mergeFiles([uploaded]);
        setAttachments(old=>[...old,uploaded]);
      }
    } catch (e) {
      if(revision===routeRevision.current)setError((e as Error).message);
    } finally {
      if(revision===routeRevision.current){
        setUploading("");
        setBusy(false);
      }
    }
  }
  async function send(e: React.FormEvent) {
    e.preventDefault();
    const revision = routeRevision.current;
    if ((!conversation && view !== "home") || (!draft.trim()&&!attachments.length) || conversationUnavailable || busy || running) return;
    setBusy(true);
    setError("");
    try {
      let target = conversation;
      if (!target) {
        target = await officeApi<Conversation>("/conversations", {agent_id: generalAssistantId});
        if(revision === routeRevision.current){
          setConversation(target);
          history.replaceState(null, "", "#work/"+target.id);
          setView("work");
        }
      }
      const result = await officeApi<Execution>(
        "/conversations/" + target.id + "/messages",
        { content: draft.trim() || "请查看并说明所附材料的内容。", effort, tool_ids:selectedTools, attachment_ids: attachments.map((f) => f.id),
          skill: selectedSkill ? {id:selectedSkill.id, version:selectedSkill.published_version} : null },
      );
      if(revision !== routeRevision.current){await refresh();return;}
      if(execution) setPreviousRuns(old=>[execution,...old]);
      setExecution(result);
      setDraft("");
      setAttachments([]);
      setSelectedSkill(null);
      setSelectedTools([]);
      const data = await officeApi<Schema["OfficeMessages"]>(
        "/conversations/" + target.id + "/messages",
      );
      if(revision === routeRevision.current) setMessages(data.items);
      await refresh();
    } catch (e) {
      if(revision===routeRevision.current)setError((e as Error).message);
    } finally {
      if(revision===routeRevision.current)setBusy(false);
    }
  }
  async function resourceState(resource: Resource, change: unknown) {
    try {
      const result = await officeApi<Resource>(
        "/" +
          (resource.kind === "skill" ? "skills" : "agents") +
          "/" +
          resource.id,
        change,
        "PATCH",
      );
      setDetail(result);
      await refresh();
    } catch (e) {
      setError((e as Error).message);
    }
  }
  if (!auth)
    return (
      <div className="of-loading" role="status">
        <Brand/>
        <span>{error || "正在打开工作台…"}</span>
      </div>
    );
  if (!auth.user)
    return (
      <AuthForm
        initialized={auth.initialized}
        onAuthenticated={() => {
          if (!location.hash) history.replaceState(null, "", "#home");
          void refreshAuth();
        }}
      />
    );
  const user = auth.user;
  const businessView = ["console", "tuning"].includes(view);
  const currentAgent = conversation
    ? agents.find((a) => a.id === conversation.agent_id)
    : null;
  const conversationUnavailable = !!conversation && (!currentAgent || currentAgent.archived ||
    (currentAgent.content as Agent).skills.some(ref => !skills.some(skill => skill.id === ref.id && !skill.archived)));
  const controlAgents = view === controlAgentsView;
  const kind = view === "skills" ? "skill" : "agent";
  const resources = view === "skills" ? skills : agents;
  const filtered = resources.filter(
    (r) =>
      (view === "skills" || (r.category === "automatic-control") === controlAgents) &&
      (filter === "archived" ? r.archived : !r.archived) &&
      (filter === "mine"
        ? r.owner_id === user.id
        : filter === "public"
          ? r.visibility === "public" && !r.builtin
          : filter === "builtin"
            ? r.builtin
            : true) &&
      (!search.trim() ||
        [r.content.title, r.content.description].some((v) =>
          v.toLowerCase().includes(search.trim().toLowerCase()),
        )),
  );
  const title = editing
    ? editing.kind === "skill"
      ? "技能编辑"
      : "智能体编辑"
    : view === "work"
      ? (conversation?.title === "新任务" ? conversation.agent_title : conversationLabel(conversation?.title ?? "对话"))
      : view === "skills"
        ? "Skill 中心"
        : view === "tools"
          ? "工具中心"

            : view === "console"
              ? "Monitor 诊断"
              : view === "tuning"
                ? "B 回路仿真调优"
                : view === "pipeline"
                  ? "自动控制系统开发"
                : view === "st-code"
                  ? "ST 代码优化"
                : view === "account"
                  ? "账号设置"
                  : view === "admin"
                    ? "账号管理"
                    : "智能体中心";
  const running = !!execution && !terminal.has(execution.status);
  const composer = <Composer key={conversation?.id??"home"} home={view==="home"} uploading={uploading}
    draft={draft} onDraft={setDraft} effort={effort} onEffort={setEffort}
    adjustable={!!modelServices?.items.find(m=>m.id===modelServices.selected)?.adjustable_effort}
    maxLength={auth.limits.message_chars} attachments={attachments} disabled={conversationUnavailable}
    busy={busy} running={running} skills={skills} skill={selectedSkill} onSkill={setSelectedSkill} tools={tools} selectedTools={selectedTools} onTools={setSelectedTools}
    onStop={()=>{if(execution) void officeApi<Execution>("/executions/"+execution.id+"/cancel",undefined,"POST")
      .then(result=>setExecution(current=>current?.id===result.id?result:current)).catch(e=>setError(e.message));}}
    onUpload={upload} onRemove={id=>setAttachments(old=>old.filter(f=>f.id!==id))} onSend={send}/>;
  return (
    <div
      className={"office-root" + (sidebarCollapsed ? " of-sidebar-collapsed" : "") + (sidebarResizing ? " of-sidebar-resizing" : "")}
      style={{ "--of-sidebar-width": sidebarWidth + "px" } as React.CSSProperties}
    >
      <aside id="office-sidebar" className="of-sidebar" aria-label="主导航">
        <div className="of-sidebar-scroll">
          <div className="wp-brand"><Brand/>
            <button aria-label="收起导航" onClick={()=>setSidebarCollapsed(true)}><Icon name="panel"/></button></div>
          <nav className="wp-nav" aria-label="工作区">
            <button className={view==="home"?"active":""} aria-current={view==="home"?"page":undefined} disabled={user.must_change_password} onClick={()=>void navigate("home")}><Icon name="compose"/>新聊天</button>
            {["agents","skills","tools"].map(id=><button key={id} disabled={user.must_change_password}
              aria-current={view===id || (controlAgents && id==="agents")?"page":undefined} className={view===id || (controlAgents && id==="agents")?"active":""} onClick={()=>void navigate(id as View)}><Icon name={id}/>{navigation.find(n=>n.id===id)?.label}</button>)}
            <button aria-expanded={more} onClick={()=>setMore(!more)} disabled={user.must_change_password}><Icon name="more"/>更多</button>
            {more && <div className="wp-more">{navigation.slice(3).map(n=><button key={n.id} aria-current={view===n.id?"page":undefined} onClick={()=>void navigate(n.id)}>{n.label}</button>)}</div>}
          </nav>
          {!user.must_change_password && <RecentChats items={conversations} current={view==="work"?conversation?.id:undefined}
            onOpen={openTask} onRename={item=>{setChatError("");setRename(item);setRenameText(item.title);}}
            onDelete={item=>{setChatError("");setConfirmDelete(item);}}/>}
        </div>
        <div className="wp-account" ref={profileMenu}>{profileOpen && <div className="wp-account-menu">
          <button onClick={()=>void navigate("account")}><Icon name="account"/>账号设置</button>
          {user.is_admin && <button onClick={()=>void navigate("admin")}><Icon name="members"/>账号管理</button>}
          <button onClick={async()=>{try{await officeApi("/auth/logout",undefined,"POST"); returnToLogin();}
            catch(e){setError((e as Error).message);}}}><Icon name="logout"/>退出登录</button>
        </div>}
          <button className="wp-profile" onClick={()=>setProfileOpen(!profileOpen)} aria-expanded={profileOpen}>
            <span className="of-avatar">{Array.from(user.display_name)[0]}</span><span>{user.display_name}<small>{user.is_admin?"管理员":"部门成员"}</small></span><Icon name="dots"/></button>
        </div>
        <div
          className="of-sidebar-resizer"
          role="separator"
          aria-label="调整主侧栏宽度"
          aria-controls="office-sidebar"
          aria-orientation="vertical"
          aria-valuemin={sidebarMinWidth}
          aria-valuemax={sidebarMaxWidth}
          aria-valuenow={sidebarWidth}
          tabIndex={0}
          title="拖动调整侧栏宽度；双击恢复默认宽度"
          onPointerDown={(e) => {
            if (e.button !== 0) return;
            e.preventDefault();
            e.currentTarget.setPointerCapture(e.pointerId);
            sidebarDrag.current = { pointerId: e.pointerId, x: e.clientX, width: sidebarWidth };
            setSidebarResizing(true);
          }}
          onPointerMove={(e) => {
            const drag = sidebarDrag.current;
            if (drag?.pointerId === e.pointerId)
              setSidebarWidth(clampSidebarWidth(drag.width + e.clientX - drag.x));
          }}
          onPointerUp={(e) => {
            if (e.currentTarget.hasPointerCapture(e.pointerId))
              e.currentTarget.releasePointerCapture(e.pointerId);
          }}
          onLostPointerCapture={() => {
            sidebarDrag.current = null;
            setSidebarResizing(false);
          }}
          onDoubleClick={() => setSidebarWidth(sidebarDefaultWidth)}
          onKeyDown={(e) => {
            const width = e.key === "ArrowLeft" ? sidebarWidth - 20
              : e.key === "ArrowRight" ? sidebarWidth + 20
              : e.key === "Home" ? sidebarMinWidth
              : e.key === "End" ? sidebarMaxWidth : null;
            if (width !== null) {
              e.preventDefault();
              setSidebarWidth(clampSidebarWidth(width));
            }
          }}
        />
      </aside>
      {!sidebarCollapsed && <button className="wp-backdrop" aria-label="关闭导航" onClick={()=>setSidebarCollapsed(true)}/>}
      <main className="of-main">
        <header className={"of-topbar" + (view === "pipeline" ? " of-topbar-compact" : "")}>
          <div className="of-top-heading">
            <button
              className="of-sidebar-toggle"
              aria-label={sidebarCollapsed ? "展开主侧栏" : "收起主侧栏"}
              aria-controls="office-sidebar"
              aria-expanded={!sidebarCollapsed}
              title={sidebarCollapsed ? "展开主侧栏" : "收起主侧栏"}
              onClick={() => setSidebarCollapsed(!sidebarCollapsed)}
            >
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                <rect x="3" y="4" width="18" height="16" rx="3" stroke="currentColor" strokeWidth="1.6" />
                <path d="M9 4v16" stroke="currentColor" strokeWidth="1.6" />
              </svg>
            </button>
            {sidebarCollapsed&&view==="home"&&<Brand/>}
            {sidebarCollapsed&&view==="work"&&<button className="wp-new" title="新聊天" aria-label="新聊天" onClick={()=>void navigate("home")}><Icon name="compose"/></button>}
            <div className="of-heading-text" hidden={view==="home"||["agents","skills","tools","account","admin",controlAgentsView].includes(view)}>

              <h1 title={title}>{title}</h1>
            </div>
          </div>
          <div
            className={
              "of-top-actions" +
              (view === "work" && conversation ? " has-task" : "")
            }
          >
            {modelServices && modelServices.items.length > 1 && (
              <label className="of-model-select" title={"后续消息使用 "+modelServices.items.find(item=>item.id===modelServices.selected)?.name}>
                <span>模型服务</span>
                <select
                  aria-label="模型服务"
                  value={modelServices.selected}
                  disabled={modelBusy}
                  onChange={(e) => void selectModelService(e.target.value)}
                >
                  {modelServices.items.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}
                    </option>
                  ))}
                </select>
                <Icon name="down"/>
              </label>
            )}
            <span role="status" className={modelReady && !modelBusy ? "sr-only" : "of-model"}>
              {modelBusy ? "切换中" : modelReady === null
                ? "连接中"
                : modelReady
                  ? "模型可用"
                  : "模型未就绪"}
            </span>
          </div>
        </header>
        {error && (
          <div className="of-error-wrap">
            <p className="error" role="alert">
              {error}
              <button onClick={() => setError("")}>关闭</button>
            </p>
          </div>
        )}
        <div
          className={
            "of-content " +
            (view === "home" ? "wp-home-content" : editing
              ? "of-editor-content"
              : ["agents","skills","tools",controlAgentsView].includes(view)
              ? "lib-content"
              : businessView
              ? "of-business-content"
              : view === "pipeline" && !user.must_change_password
              ? "of-pipeline-content"
              : view === "work" && conversation
                ? "of-chat-content"
                : "")
          }
        >
          {view === "home" && !user.must_change_password ? <section className="wp-home">
            <h1>{user.display_name}，我能帮你做些什么？</h1>{composer}
          </section> : user.must_change_password || view === "account" ? (
            <AccountPanel user={user} onChanged={returnToLogin} />
          ) : view === "admin" && user.is_admin ? (
            <AdminPanel currentUser={user.id} openAccount={()=>void navigate("account")} />
          ) : !catalogReady && ["agents","skills","tools",controlAgentsView].includes(view) ? (
            <p role="status">正在读取资源…</p>
          ) : editing ? (
            <ResourceEditor limits={auth.limits}
              key={
                editing.resource?.id ?? editing.initialSkill?.id ?? editing.kind
              }
              {...editing}
              skills={skills}
              tools={tools}
              onClose={() => setEditing(null)}
              onSaved={(r) => {
                setEditing(null);
                openProfile(r, true);
                void refresh();
              }}
            />
          ) : businessView ? (
            <div className="of-business">
              {renderLegacy(
                view as "console" | "tuning",
                (v) => void navigate(v === "chat" ? "home" : v as View),
              )}
            </div>
          ) : view === "pipeline" ? (
            <ControlPipeline />
          ) : view === "st-code" ? (
            <STWorkspace />
          ) : view === "tools" ? (
            <ToolWorkspace limits={auth.limits}
              tools={tools}
              files={files}
              onFiles={mergeFiles}
              isAdmin={user.is_admin}
              onRefresh={refresh}
            />
          ) : view === "work" ? (
            conversation ? (
              <>
                <div
                  className="of-chat-scroll"
                  ref={chatScroll.transcript}
                  onScroll={chatScroll.onScroll}
                >
                  <div className="of-chat-inner" ref={chatScroll.content}>
                    {messages.length === 0 && !busy && <div className="of-task-intro"><h2>{conversation.agent_title}</h2><p>{conversation.greeting}</p>{!!conversation.examples?.length && <div className="wp-prompts">{conversation.examples.map((example,i)=><button key={i} onClick={()=>{setDraft(example);document.querySelector<HTMLTextAreaElement>(".wp-composer textarea")?.focus();}}>{example}</button>)}</div>}</div>}
                    <Transcript messages={messages} runs={execution?[execution,...previousRuns]:previousRuns}/>
                  </div>
                </div>
                <div className="wp-chat-dock">
                {chatScroll.showLatest && (
                  <button aria-label="↓ 回到最新消息" title="回到最新消息"
                    className="of-latest"
                    onClick={chatScroll.scrollToLatest}
                  >
                    <Icon name="send"/>
                  </button>
                )}
                {conversationUnavailable && <p role="status">此智能体或技能已停用，请选择可用智能体开始新聊天。</p>}
                {composer}
                </div>
              </>
            ) : <p role="status">正在打开对话…</p>
          ) : detail ? (
            <ResourceProfile r={detail} skills={skills} tools={tools} busy={busy} back={closeProfile}
              use={()=>detail.kind==="agent"?void start(detail):setEditing({kind:"agent",initialSkill:detail})}
              edit={()=>setEditing({kind:detail.kind,resource:detail})} change={v=>void resourceState(detail,v)}
              remove={()=>{setResourceDeleteError("");setResourceToDelete(detail);}}/>
          ) : (
            <ResourceLibrary skill={kind==="skill"} control={controlAgents} items={filtered} filter={filter} search={search}
              onFilter={setFilter} onSearch={setSearch} category={v=>void navigate(v?controlAgentsView:"agents")}
              create={()=>setEditing({kind})} open={openProfile} busy={busy}
              use={r=>r.kind==="agent"?void start(r):setEditing({kind:"agent",initialSkill:r})}/>
          )}
        </div>
      </main>
      {resourceToDelete && <dialog ref={resourceModal} className="of-modal" aria-label="删除资源" onCancel={e => { if (resourceDeleting) e.preventDefault(); else setResourceToDelete(null); }}>
        <h2>删除{resourceToDelete.kind === "skill" ? " Skill" : "智能体"}</h2>
        <p>确认删除“{resourceToDelete.content.title}”？此操作无法撤销。</p>
        {resourceToDelete.kind === "skill" && <p>仍在使用的 Skill 可以归档。</p>}
        {resourceDeleteError && <p className="error" role="alert">{resourceDeleteError}</p>}
        <div className="of-actions">
          <button disabled={resourceDeleting} onClick={() => setResourceToDelete(null)}>取消</button>
          <button className="of-danger" disabled={resourceDeleting} onClick={async () => {
            setResourceDeleting(true); setResourceDeleteError("");
            try {
              await officeApi("/" + (resourceToDelete.kind === "skill" ? "skills" : "agents") + "/" + resourceToDelete.id, undefined, "DELETE");
              closeProfile(); setResourceToDelete(null); await refresh();
            } catch (e) { setResourceDeleteError((e as Error).message); }
            finally { setResourceDeleting(false); }
          }}>{resourceDeleting ? "删除中…" : "确认删除"}</button>
        </div>
      </dialog>}
      {(confirmDelete || rename) && (
        <dialog
          ref={modal}
          className="of-modal"
          onCancel={e => {
            if(chatSaving){e.preventDefault();return;}
            setRename(null);
            setConfirmDelete(null);
          }}
          aria-label={rename ? "重命名对话" : "删除对话"}
        >
          <h2>{rename ? "重命名对话" : "删除对话"}</h2>
          {chatError&&<p className="error" role="alert">{chatError}</p>}
          {rename ? (
            <form
              onSubmit={async (e) => {
                e.preventDefault();
                if(chatSaving||!renameText.trim())return;
                setChatSaving(true);
                setChatError("");
                try {
                  const renamed = await officeApi<Conversation>(
                    "/conversations/" + rename.id,
                    { title: renameText.trim() },
                    "PATCH",
                  );
                  setConversations(items=>items.map(item=>item.id===renamed.id?renamed:item));
                  setConversation(current=>current?.id===renamed.id?renamed:current);
                  setRename(null);
                } catch (e) {
                  setChatError((e as Error).message);
                } finally {
                  setChatSaving(false);
                }
              }}
            >
              <label>
                对话名称
                <input
                  autoFocus
                  required
                  maxLength={80}
                  disabled={chatSaving}
                  value={renameText}
                  onChange={e=>{setChatError("");setRenameText(e.target.value);}}
                />
              </label>
              <div className="of-actions">
                <button type="button" disabled={chatSaving} onClick={() => setRename(null)}>
                  取消
                </button>
                <button className="of-primary" disabled={chatSaving||!renameText.trim()}>{chatSaving?"正在保存…":"保存"}</button>
              </div>
            </form>
          ) : (
            <>
              <p>
                确认删除“{confirmDelete?.title}
                ”的对话记录？正在执行的任务需要先取消。
              </p>
              <div className="of-actions">
                <button disabled={chatSaving} onClick={() => setConfirmDelete(null)}>取消</button>
                <button
                  className="of-danger"
                  disabled={chatSaving}
                  onClick={async () => {
                    if(chatSaving || !confirmDelete)return;
                    setChatSaving(true);
                    setChatError("");
                    try {
                      await officeApi(
                        "/conversations/" + confirmDelete.id,
                        undefined,
                        "DELETE",
                      );
                      const deletedId = confirmDelete.id;
                      setConversations(items=>items.filter(item=>item.id!==deletedId));
                      setConfirmDelete(null);
                      if (conversation?.id === deletedId) void navigate("home");
                    } catch (e) {
                      setChatError((e as Error).message);
                    } finally {
                      setChatSaving(false);
                    }
                  }}
                >
                  {chatSaving?"正在删除…":"删除对话"}
                </button>
              </div>
            </>
          )}
        </dialog>
      )}
    </div>
  );
}
