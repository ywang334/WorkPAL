"""Per-account storage ledger over the existing file registry."""

from sqlalchemy import case, func, or_, select, true

from packages.adapters.platform_store import conversations, executions, files, messages
from packages.domain.core import DomainError
from packages.workpal import configuration

SIZE = files.c.data["size"].as_integer()
GENERATED = or_(
    files.c.execution_id.is_not(None), files.c.data["origin"].as_string() == "generated"
)
ORIGIN = case((GENERATED, "generated"), else_="uploaded")
CREATED = files.c.data["created_at"].as_string()
TITLE = conversations.c.data["title"].as_string()
GROUP_ID = func.coalesce(conversations.c.id, "unassigned")


def quota_bytes(c, owner):
    from packages.adapters.administration import effective, users
    row = c.execute(effective().where(users.c.id == owner)).first()
    gb = row.effective_storage_gb if row else configuration()["user_management"]["storage_quota_gb"]
    return gb * 1024**3


def usage(c, owner):
    total, generated, count = c.execute(
        select(
            func.coalesce(func.sum(SIZE), 0),
            func.coalesce(func.sum(case((GENERATED, SIZE), else_=0)), 0),
            func.count(),
        ).where(files.c.owner_id == owner)
    ).one()
    return dict(
        used_bytes=total,
        quota_bytes=quota_bytes(c, owner),
        generated_bytes=generated,
        uploaded_bytes=total - generated,
        count=count,
    )


def check_space(c, owner, incoming):
    used = c.scalar(select(func.coalesce(func.sum(SIZE), 0)).where(files.c.owner_id == owner))
    limit = quota_bytes(c, owner)
    if used + incoming > limit or used >= limit:
        missing = max(used + incoming - limit, 1)
        unit, divisor = next(
            (u, d)
            for u, d in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024), ("B", 1))
            if missing >= d
        )
        amount = ((missing * 10 + divisor - 1) // divisor) / 10
        raise DomainError(
            "STORAGE_QUOTA_EXCEEDED",
            f"个人空间不足，本次文件未保存。请在「个人空间」清理至少 {amount:g} {unit} 后重试。",
            409,
        )


def _stored(owner, origin, search):
    source = files.outerjoin(
        conversations,
        (conversations.c.id == files.c.conversation_id) & (conversations.c.owner_id == owner),
    )
    filters = [files.c.owner_id == owner]
    if origin != "all":
        filters.append(ORIGIN == origin)
    if term := search.strip():
        filters.append(
            or_(
                files.c.data["name"].as_string().icontains(term, autoescape=True),
                func.coalesce(TITLE, "未关联会话").icontains(term, autoescape=True),
            )
        )
    return source, filters


def list_groups(c, owner, origin, search, sort, offset, limit):
    """Page conversations before opening any file lists, including unassigned files."""
    source, filters = _stored(owner, origin, search)
    size = func.sum(SIZE).label("size")
    latest = func.max(CREATED).label("latest_at")
    order = [size.desc(), latest.desc()] if sort == "size" else [latest.desc()]
    query = (
        select(
            GROUP_ID.label("id"),
            TITLE.label("title"),
            func.count().label("count"),
            func.sum(case((GENERATED, 1), else_=0)).label("generated_count"),
            size,
            latest,
        )
        .select_from(source)
        .where(*filters)
        .group_by(conversations.c.id)
        .order_by(*order, GROUP_ID)
        .offset(offset)
        .limit(limit)
    )
    count = select(func.count(GROUP_ID.distinct())).select_from(source).where(*filters)
    return dict(
        items=[dict(row) for row in c.execute(query).mappings()],
        total=c.scalar(count),
        usage=usage(c, owner),
    )


def list_files(c, owner, info, origin, search, sort, offset, limit, group_id=None):
    source, filters = _stored(owner, origin, search)
    if group_id is not None:
        filters.append(GROUP_ID == group_id)
    recent = CREATED.desc()
    order = [SIZE.desc(), recent] if sort == "size" else [recent]
    query = (
        select(files, ORIGIN.label("origin"), TITLE.label("title"))
        .select_from(source)
        .where(*filters)
        .order_by(*order, files.c.id)
        .offset(offset)
        .limit(limit)
    )
    return dict(
        usage=usage(c, owner),
        total=c.scalar(select(func.count()).select_from(source).where(*filters)),
        items=[
            dict(**info(row).model_dump(), origin=row["origin"], conversation_title=row["title"])
            for row in c.execute(query).mappings()
        ],
    )


def detach_files(c, owner, ids):
    """Detach only the selected file cards. Keep the text and unrelated chat history."""
    ids = set(ids)
    rows = (
        c.execute(select(files).where(files.c.owner_id == owner, files.c.id.in_(ids)))
        .mappings()
        .all()
    )
    if len(rows) != len(ids):
        raise DomainError("NOT_FOUND", "文件不存在或已删除，请刷新个人空间。", 404)

    linked = {r["conversation_id"] for r in rows if r["conversation_id"]}
    jobs = {r["execution_id"] for r in rows if r["execution_id"]}
    refs = func.json_each(messages.c.data, "$.files").table_valued("value").alias()
    cards = (
        c.execute(
            select(messages)
            .join(conversations, messages.c.conversation_id == conversations.c.id)
            .join(refs, true())
            .where(
                conversations.c.owner_id == owner, func.json_extract(refs.c.value, "$.id").in_(ids)
            )
            .distinct()
        )
        .mappings()
        .all()
    )
    linked.update(m["conversation_id"] for m in cards)
    for eid, data in c.execute(
        select(executions.c.id, executions.c.data).where(
            executions.c.owner_id == owner, executions.c.status.in_(("queued", "running"))
        )
    ):
        if eid in jobs or data.get("conversation_id") in linked:
            raise DomainError("FILE_IN_USE", "所选文件正在任务中使用，请等任务结束后再删除。", 409)
    for message in cards:
        data = message["data"]
        data["files"] = [f for f in data["files"] if f["id"] not in ids]
        c.execute(messages.update().where(messages.c.id == message["id"]).values(data=data))
    for eid, data in c.execute(
        select(executions.c.id, executions.c.data).where(
            executions.c.owner_id == owner, executions.c.id.in_(jobs)
        )
    ).all():
        result = data.get("result") or {}
        if delivery := result.get("delivery"):
            delivery["files"] = [fid for fid in delivery["files"] if fid not in ids]
            if not delivery["files"]:
                del result["delivery"]
            c.execute(executions.update().where(executions.c.id == eid).values(data=data))
    return rows
