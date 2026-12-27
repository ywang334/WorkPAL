"""Account policies and single-use invitations. Caller owns the write transaction."""

import secrets
import time
from datetime import datetime, timezone

from sqlalchemy import Column, ForeignKey, Integer, String, Table, func, select
from sqlalchemy.dialects.sqlite import insert

from packages.adapters.platform_store import metadata, token_hash, users
from packages.contracts.common import now, uid
from packages.domain.core import DomainError
from packages.workpal import configuration


def limit_fields():
    return Column("concurrency", Integer), Column("storage_gb", Integer)


groups = Table(
    "platform_group",
    metadata,
    Column("id", String, primary_key=True),
    Column("name", String, unique=True, nullable=False),
    *limit_fields(),
)
policies = Table(
    "platform_policy",
    metadata,
    Column("user_id", ForeignKey(users.c.id), primary_key=True),
    Column("group_id", ForeignKey(groups.c.id), index=True),
    *limit_fields(),
)
invites = Table(
    "platform_invitation",
    metadata,
    Column("id", String, primary_key=True),
    Column("digest", String, unique=True, nullable=False),
    Column("suffix", String, nullable=False),
    Column("group_id", ForeignKey(groups.c.id, ondelete="SET NULL")),
    Column("created_by", ForeignKey(users.c.id), nullable=False),
    Column("created_at", String, nullable=False),
    Column("expires", Integer, nullable=False),
    Column("used_by", ForeignKey(users.c.id)),
    Column("revoked_at", String),
)
usage = Table(
    "platform_usage",
    metadata,
    Column("owner_id", String, primary_key=True),
    Column("source", String, primary_key=True),
    Column("ref", String, primary_key=True),
    Column("day", String, nullable=False, index=True),
    Column("tokens", Integer, nullable=False),
)
holds = Table(
    "platform_research_hold",
    metadata,
    Column("session_id", String, primary_key=True),
    Column("owner_id", String, nullable=False),
    Column("run_id", String, nullable=False),
)


def defaults():
    cfg = configuration()
    return dict(
        concurrency=cfg["scheduling"]["per_user"],
        storage_gb=cfg["user_management"]["storage_quota_gb"],
    )


def effective(*fields):
    return select(
        users.c.id,
        *fields,
        *(
            func.coalesce(policies.c[k], groups.c[k], v).label("effective_" + k)
            for k, v in defaults().items()
        ),
    ).select_from(users.outerjoin(policies).outerjoin(groups))


def require_group(c, key):
    if key is not None and not c.scalar(select(groups.c.id).where(groups.c.id == key)):
        raise DomainError("NOT_FOUND", "分组不存在，请刷新后重试", 404)


def set_policy(c, owner, fields):
    if not c.scalar(select(users.c.id).where(users.c.id == owner)):
        raise DomainError("NOT_FOUND", status=404)
    require_group(c, fields["group_id"])
    c.execute(
        insert(policies)
        .values(user_id=owner, **fields)
        .on_conflict_do_update(index_elements=["user_id"], set_=fields)
    )


def save_group(c, fields, key=None):
    name = fields["name"] = fields["name"].strip()
    if not name:
        raise DomainError("EMPTY_NAME", "请填写分组名称", 422)
    require_group(c, key)
    if c.scalar(
        select(groups.c.id).where(func.lower(groups.c.name) == name.lower(), groups.c.id != key)
    ):
        raise DomainError("DUPLICATE_GROUP", "已使用该组名", 409)
    if key:
        c.execute(groups.update().where(groups.c.id == key).values(**fields))
    else:
        key = uid()
        c.execute(groups.insert().values(id=key, **fields))
    return {"id": key}


def unused():
    return (
        invites.c.used_by.is_(None),
        invites.c.revoked_at.is_(None),
        invites.c.expires > int(time.time()),
    )


def remove_group(c, key):
    require_group(c, key)
    if c.scalar(select(policies.c.user_id).where(policies.c.group_id == key)):
        raise DomainError("GROUP_IN_USE", "请先移出组内成员", 409)
    if c.scalar(select(invites.c.id).where(invites.c.group_id == key, *unused())):
        raise DomainError("GROUP_IN_USE", "请先撤销该组尚可使用的注册码", 409)
    c.execute(groups.delete().where(groups.c.id == key))


def issue(c, admin, group_id=None, days=7, count=1):
    require_group(c, group_id)
    codes = []
    for _ in range(count):
        code = secrets.token_hex(10).upper()
        c.execute(
            invites.insert().values(
                id=uid(),
                digest=token_hash(code),
                suffix=code[-4:],
                group_id=group_id,
                created_by=admin,
                created_at=now(),
                expires=int(time.time()) + days * 86400,
            )
        )
        codes.append("-".join(code[i : i + 5] for i in range(0, len(code), 5)))
    return codes


def code_digest(code):
    return token_hash(code.strip().replace("-", "").upper())


def validate_invitation(engine, code):
    # Reject anonymous invalid attempts before password hashing and username lookup.
    with engine.connect() as c:
        if not c.scalar(
            select(invites.c.id).where(invites.c.digest == code_digest(code), *unused())
        ):
            raise DomainError("INVALID_CODE", "注册码无效、已使用或已过期", 422)


def redeem(c, code, owner):
    digest = code_digest(code)
    result = c.execute(
        invites.update().where(invites.c.digest == digest, *unused()).values(used_by=owner)
    )
    if not result.rowcount:
        raise DomainError("INVALID_CODE", "注册码无效、已使用或已过期", 422)
    group = c.scalar(select(invites.c.group_id).where(invites.c.digest == digest))
    if group:
        c.execute(policies.insert().values(user_id=owner, group_id=group))


def invitations(c):
    fields = [col for col in invites.c if col.name not in ("digest", "created_by")]
    for row in c.execute(select(*fields).order_by(invites.c.created_at.desc())).mappings():
        status = (
            "used"
            if row.used_by
            else "revoked"
            if row.revoked_at
            else "expired"
            if row.expires <= time.time()
            else "available"
        )
        yield {
            **row,
            "status": status,
            "expires": datetime.fromtimestamp(row.expires, timezone.utc).isoformat(),
        }
