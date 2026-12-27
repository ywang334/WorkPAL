"""Ownership, immutable releases and dependency checks for user-authored assistants."""

import hashlib

from sqlalchemy import or_, select

from packages.adapters.assistant_profile import (
    NATIVE_SKILL_IDS,
    NATIVE_SKILLS,
    SKILL_ORIGINS,
    skill_source,
)
from packages.adapters.control_assistants import (
    COMMON_INSTRUCTIONS,
    CONTROL_AGENT_IDS,
    CONTROL_AGENT_PREFIX,
    CONTROL_ASSISTANTS,
    CONTROL_CATEGORY,
)
from packages.adapters.platform_store import executions, resources, versions
from packages.adapters.skill_bundle import invalid, skill_tree
from packages.contracts.common import now, uid
from packages.contracts.office import AgentContent, ResourceInfo, SkillContent
from packages.domain.core import DomainError
from packages.workpal import installation_path

GENERAL_AGENT = "builtin-agent-general-assistant"
CATALOG = select(resources).where(
    or_(
        resources.c.kind != "skill",
        ~resources.c.builtin,
        resources.c.id.in_(NATIVE_SKILL_IDS),
    )
)


def skill_markdown(content):
    return f"# {content['title']}\n\n{content['description']}\n\n" + "\n\n".join(
        f"## {label}\n\n{content.get(key) or '未额外指定'}"
        for key, label in (
            ("applicability", "适用条件"),
            ("inputs", "输入要求"),
            ("instructions", "执行步骤"),
            ("exceptions", "异常处理"),
            ("output_format", "输出要求"),
        )
    )


class ResourceService:
    def __init__(self, platform):
        self.p = platform

    def exists(self, resource_id):
        with self.p.engine.connect() as c:
            return (
                c.execute(select(resources.c.id).where(resources.c.id == resource_id)).first()
                is not None
            )

    def deleted(self, resource_id):
        from packages.adapters.storage import idempotency

        marker = hashlib.sha256(("office-resource-deleted:" + resource_id).encode()).hexdigest()
        with self.p.engine.connect() as c:
            return (
                c.execute(select(idempotency.c.key).where(idempotency.c.key == marker)).first()
                is not None
            )

    def row(self, resource_id, user, conn, edit=False, allow_archived=False, *, bound=False):
        # Conversations pin their agent release, including its original dependencies.
        query = select(resources) if bound else CATALOG
        row = conn.execute(query.where(resources.c.id == resource_id)).mappings().first()
        if not row or (
            row["owner_id"] != user
            and (row["visibility"] != "public" or not row["published_version"] or row["archived"])
        ):
            raise DomainError("NOT_FOUND", status=404)
        if edit and row["builtin"]:
            raise DomainError("RESOURCE_READ_ONLY", "内置资源只允许查看", 403)
        if edit and row["owner_id"] != user:
            raise DomainError("RESOURCE_READ_ONLY", "仅创建者可以维护自己的资源", 403)
        if row["archived"] and not allow_archived:
            raise DomainError("RESOURCE_ARCHIVED", "资源已归档", 409)
        return dict(row)

    def version(self, resource_id, version, user, conn, *, bound=False):
        row = self.row(resource_id, user, conn, bound=bound)
        content = conn.execute(
            select(versions.c.content).where(
                versions.c.resource_id == resource_id, versions.c.version == version
            )
        ).scalar_one_or_none()
        if content is None:
            raise DomainError("VERSION_NOT_FOUND", "发布版本不存在", 404)
        return row, content

    def info(self, row, user, conn, *, detail=False):
        own = row["owner_id"] == user
        content = row["draft"]
        if not own:
            content = conn.execute(
                select(versions.c.content).where(
                    versions.c.resource_id == row["id"],
                    versions.c.version == row["published_version"],
                )
            ).scalar_one()
        document = None
        if row["kind"] == "skill" and not detail and content.get("files"):
            # The catalog is fetched on every conversation refresh. Send scripts only on request.
            content = {**content, "files": {}}
        if row["builtin"] and (name := NATIVE_SKILL_IDS.get(row["id"])):
            document = {"name": name, **SKILL_ORIGINS[name]}
            if detail:
                try:
                    document["source"] = skill_source(installation_path("catalog"), name)
                except (OSError, ValueError) as exc:
                    raise DomainError(
                        "SKILL_UNAVAILABLE", f"无法读取 {name} 的 SKILL.md，请检查内置技能目录。", 503
                    ) from exc
        return ResourceInfo(
            id=row["id"],
            kind=row["kind"],
            owner_id=row["owner_id"],
            visibility=row["visibility"],
            builtin=row["builtin"],
            archived=row["archived"],
            published_version=row["published_version"],
            content=content,
            editable=own and not row["builtin"],
            created_at=row["created_at"],
            category=CONTROL_CATEGORY if row["builtin"] and row["id"] in CONTROL_AGENT_IDS else None,
            document_skill=document,
        )

    def list(self, kind, user):
        with self.p.engine.connect() as c:
            rows = (
                c.execute(
                    CATALOG
                    .where(
                        resources.c.kind == kind,
                        or_(
                            resources.c.owner_id == user,
                            (resources.c.visibility == "public")
                            & (resources.c.published_version > 0)
                            & ~resources.c.archived,
                        ),
                    )
                    .order_by(resources.c.created_at.desc())
                )
                .mappings()
                .all()
            )
            return [self.info(r, user, c) for r in rows]

    def get(self, resource_id, user):
        with self.p.engine.connect() as c:
            return self.info(self.row(resource_id, user, c, allow_archived=True), user, c, detail=True)

    def normalize(self, kind, content, user, conn):
        value = (
            (SkillContent if kind == "skill" else AgentContent)
            .model_validate(content)
            .model_dump(mode="json")
        )
        if kind == "skill":
            if value["name"]:
                skill_tree(value)
            elif value["files"]:
                raise invalid("含有附带文件的 Skill 需要填写目录名。")
        if kind == "agent":
            for ref in value["skills"]:
                row, skill = self.version(ref["id"], ref["version"], user, conn)
                if row["kind"] != "skill":
                    raise DomainError("INVALID_SKILL", status=422)
        return value

    def create(self, kind, user, content, resource_id=None, visibility="private", publish=False):
        if resource_id and self.deleted(resource_id):
            raise DomainError("RESOURCE_DELETED", "此资源已删除，请使用新的创建请求。", 409)
        with self.p.engine.begin() as c:
            value = self.normalize(kind, content, user, c)
            row = dict(
                id=resource_id or uid(),
                kind=kind,
                owner_id=user,
                visibility=visibility,
                builtin=False,
                archived=False,
                published_version=0,
                draft=value,
                created_at=now(),
            )
            if publish:
                self.dependencies(row, value, user, c, visibility == "public")
                row["published_version"] = 1
            c.execute(resources.insert().values(**row))
            if publish:
                c.execute(
                    versions.insert().values(
                        resource_id=row["id"], version=1, content=value, created_at=now()
                    )
                )
            return self.info(row, user, c, detail=True)

    def update(self, resource_id, user, content, visibility=None, publish=False, key=None):
        import json

        from packages.adapters.storage import idempotency

        with self.p.engine.begin() as c:
            row = self.row(resource_id, user, c, edit=True)
            marker = hashlib.sha256(f"{user}:office-save:{resource_id}:{key}".encode()).hexdigest()
            request_hash = hashlib.sha256(
                json.dumps([content, visibility, publish], sort_keys=True).encode()
            ).hexdigest()
            if key:
                previous = c.execute(
                    select(idempotency.c.hash).where(idempotency.c.key == marker)
                ).scalar_one_or_none()
                if previous:
                    if previous != request_hash:
                        raise DomainError("IDEMPOTENCY_CONFLICT", status=409)
                    return self.info(row, user, c, detail=True)
            value = self.normalize(row["kind"], content, user, c)
            changes = {"draft": value}
            target_visibility = visibility or row["visibility"]
            if publish:
                self.dependencies(row, value, user, c, target_visibility == "public")
                version = row["published_version"] + 1
                c.execute(
                    versions.insert().values(
                        resource_id=resource_id, version=version, content=value, created_at=now()
                    )
                )
                changes["published_version"] = version
            if visibility is not None:
                # Until publication, public drafts remain visible only to their owner.
                if not publish and visibility == "public" and row["published_version"]:
                    published = c.execute(
                        select(versions.c.content).where(
                            versions.c.resource_id == resource_id,
                            versions.c.version == row["published_version"],
                        )
                    ).scalar_one()
                    self.dependencies(row, published, user, c, True)
                changes["visibility"] = visibility
            c.execute(resources.update().where(resources.c.id == resource_id).values(**changes))
            if key:
                c.execute(
                    idempotency.insert().values(
                        key=marker, hash=request_hash, data={"resource_id": resource_id}
                    )
                )
            return self.info({**row, **changes}, user, c, detail=True)

    def dependencies(self, row, content, user, conn, publishing_public=False):
        if row["kind"] == "agent":
            directories = set()
            for ref in content["skills"]:
                try:
                    skill_row, skill = self.version(ref["id"], ref["version"], user, conn, bound=True)
                except DomainError as exc:
                    raise DomainError(
                        "SKILL_UNAVAILABLE",
                        "绑定的 Skill 已归档、改为私有或版本不可用，请创建者更新智能体配置",
                        409,
                    ) from exc
                if publishing_public and skill_row["visibility"] != "public":
                    raise DomainError("PRIVATE_DEPENDENCY", "请先将引用的 Skill 发布为公共", 409)
                if name := skill.get("name"):
                    if name in directories:
                        raise invalid(f"绑定了重名的 Skill 目录 {name}，请修改目录名。")
                    directories.add(name)

    def publish(self, resource_id, user):
        with self.p.engine.begin() as c:
            row = self.row(resource_id, user, c, edit=True)
            value = self.normalize(row["kind"], row["draft"], user, c)
            self.dependencies(row, value, user, c, row["visibility"] == "public")
            version = row["published_version"] + 1
            c.execute(
                versions.insert().values(
                    resource_id=resource_id, version=version, content=value, created_at=now()
                )
            )
            c.execute(
                resources.update()
                .where(resources.c.id == resource_id)
                .values(published_version=version, draft=value)
            )
            return self.info({**row, "published_version": version, "draft": value}, user, c, detail=True)

    def state(self, resource_id, user, visibility=None, archived=None):
        with self.p.engine.begin() as c:
            row = self.row(resource_id, user, c, edit=True, allow_archived=True)
            values = {
                k: v
                for k, v in dict(visibility=visibility, archived=archived).items()
                if v is not None
            }
            if visibility == "public":
                if row["published_version"]:
                    content = c.execute(
                        select(versions.c.content).where(
                            versions.c.resource_id == resource_id,
                            versions.c.version == row["published_version"],
                        )
                    ).scalar_one()
                    self.dependencies(row, content, user, c, True)
            c.execute(resources.update().where(resources.c.id == resource_id).values(**values))
            return self.info({**row, **values}, user, c, detail=True)

    def delete(self, resource_id, user):
        """Remove the resource and releases; task messages and files remain independent."""
        from packages.adapters.storage import idempotency

        with self.p.engine.begin() as c:
            row = self.row(resource_id, user, c, edit=True, allow_archived=True)
            if row["kind"] == "skill":
                # Check every release as well as drafts, including archived agents which
                # could be restored. Never silently remove somebody else's dependency.
                contents = list(
                    c.execute(
                        select(resources.c.draft).where(resources.c.kind == "agent")
                    ).scalars()
                )
                contents += list(
                    c.execute(
                        select(versions.c.content)
                        .join(resources, resources.c.id == versions.c.resource_id)
                        .where(resources.c.kind == "agent")
                    ).scalars()
                )
                if any(
                    ref["id"] == resource_id
                    for content in contents
                    for ref in content.get("skills", [])
                ):
                    raise DomainError(
                        "RESOURCE_IN_USE",
                        "此 Skill 仍被智能体草稿或发布版本引用，请先删除相关智能体；需要停用并保留引用时可使用归档。",
                        409,
                    )
            for execution in c.execute(
                select(executions.c.data).where(executions.c.status.in_(["running", "queued"]))
            ).scalars():
                if execution.get("payload", {}).get("agent_id") == resource_id:
                    raise DomainError(
                        "RESOURCE_BUSY",
                        "此智能体有任务正在执行或排队，请先取消或等待任务结束。",
                        409,
                    )
            c.execute(versions.delete().where(versions.c.resource_id == resource_id))
            c.execute(resources.delete().where(resources.c.id == resource_id))
            # A content-free marker prevents legacy import or an old create retry
            # from resurrecting a resource after its content has been removed.
            marker = hashlib.sha256(("office-resource-deleted:" + resource_id).encode()).hexdigest()
            c.execute(
                idempotency.insert().values(key=marker, hash=marker, data={"deleted": resource_id})
            )

    def snapshot(self, resource_id, version, user, selected_skill=None):
        with self.p.engine.connect() as c:
            row = self.row(resource_id, user, c)
            if row["kind"] != "agent":
                raise DomainError("AGENT_REQUIRED", "请选择智能体", 422)
            version = version or row["published_version"]
            row, content = self.version(resource_id, version, user, c)
            self.dependencies(row, content, user, c)
            skills = []
            refs = list(content.get("skills", []))
            if selected_skill:
                skill_row, _ = self.version(selected_skill["id"], selected_skill["version"], user, c)
                if skill_row["kind"] != "skill":
                    raise DomainError("SKILL_UNAVAILABLE", "请选择已发布的 Skill", 422)
                refs = [ref for ref in refs if ref["id"] != selected_skill["id"]]
                refs.append(selected_skill)
            for ref in refs:
                skill_row, skill = self.version(ref["id"], ref["version"], user, c, bound=True)
                item = {"id": ref["id"], "version": ref["version"], "title": skill["title"]}
                if skill_row["builtin"] and (name := NATIVE_SKILL_IDS.get(ref["id"])):
                    item["native"] = name
                elif skill.get("name"):
                    name = skill["name"]
                    if any(s.get("native") == name for s in skills):
                        raise invalid(f"绑定了重名的 Skill 目录 {name}，请修改目录名。")
                    item.update(native=name, bundle=skill_tree(skill))
                else:
                    item["markdown"] = skill_markdown(skill)
                skills.append(item)
            return {"id": resource_id, "version": version, "content": content, "skills": skills}

    def seed(self, admin):

        samples = [
            (
                "weekly-report",
                "工作记录转周报",
                "读取工作记录，汇总完成情况、异常和待办，生成周报文件。",
                "先读取并检查工作记录的字段，缺少必要信息时向用户询问。使用工具汇总完成情况、延期事项和待办；根据真实记录编写周报，最后输出 DOCX。不得编造记录或声称文件已经生成。",
            ),
            (
                "material-review",
                "材料完整性检查",
                "检查文档是否覆盖用户要求的事项，生成检查清单。",
                "分段读取材料，先明确检查标准；区分缺失、矛盾和待确认内容，引用材料中的位置。生成 Markdown 检查清单，不能把推测当作原文事实。",
            ),
            (
                "table-summary",
                "表格汇总",
                "检查并整理表格，按指定字段汇总并导出。",
                "读取工作表和字段，确认分组列与统计列；检查缺失、类型和重复，用代码完成统计。输出处理说明和汇总表格。",
            ),
        ]
        with self.p.engine.begin() as conn:
            for resource_id, name in reversed(NATIVE_SKILL_IDS.items()):
                self.release_builtin(conn, admin, "skill", resource_id, NATIVE_SKILLS[name])
            self.release_builtin(conn, admin, "agent", GENERAL_AGENT, dict(
                title="通用助手",
                description="支持问答、写作、资料分析、编程和文件处理，可结合任务使用技能和工具。",
                greeting="可以直接提问，也可以上传材料，告诉我你想完成什么。",
                examples=["帮我把一段工作说明写得更清楚。", "帮我整理一个会议议程。", "我有一份表格，应该怎样汇总？"],
                skills=[],
            ))
            for key, title, description, instructions in samples:
                self.release_builtin(conn, admin, "agent", "builtin-agent-" + key, dict(
                    title=title + "助手",
                    description=description,
                    instructions=instructions,
                    greeting="请上传需要处理的材料，并说明你的要求。",
                    examples=[description],
                    skills=[],
                ))
            for key, spec in reversed(CONTROL_ASSISTANTS.items()):
                self.release_builtin(conn, admin, "agent", CONTROL_AGENT_PREFIX + key, dict(
                    title=spec.title,
                    description=spec.description,
                    instructions=(
                        f"#### 输入要求\n\n{spec.inputs}\n\n#### 分析步骤\n\n{spec.instructions}\n\n"
                        f"{COMMON_INSTRUCTIONS}\n\n#### 输出要求\n\n{spec.output}"
                    ),
                    greeting=spec.inputs,
                    examples=list(spec.examples),
                    skills=[],
                ))

    def release_builtin(self, conn, admin, kind, resource_id, content):
        value = self.normalize(kind, content, admin, conn)
        row = conn.execute(select(resources).where(resources.c.id == resource_id)).mappings().first()
        if row and row["published_version"] and row["builtin"]:
            previous = row["draft"]
            if kind == "skill":
                previous = {"name": "", "files": {}, **previous}
            if previous == value:
                return row["published_version"]

        # A restored publication pointer may precede newer immutable releases.
        latest = conn.execute(
            select(versions.c.version).where(versions.c.resource_id == resource_id)
            .order_by(versions.c.version.desc()).limit(1)
        ).scalar_one_or_none()
        version = (latest or 0) + 1
        created_at = now()
        changes = dict(draft=value, published_version=version, builtin=True)
        if row:
            conn.execute(resources.update().where(resources.c.id == resource_id).values(**changes))
        else:
            conn.execute(resources.insert().values(
                id=resource_id,
                kind=kind,
                owner_id=admin,
                visibility="public",
                archived=False,
                created_at=created_at,
                **changes,
            ))
        conn.execute(versions.insert().values(
            resource_id=resource_id, version=version, content=value, created_at=created_at,
        ))
        return version
