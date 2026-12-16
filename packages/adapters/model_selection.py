"""User model preferences and immutable task bindings; credentials stay in server config."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from functools import wraps

from sqlalchemy import select

from packages.adapters.storage import settings
from packages.domain.core import DomainError, digest

current_model = ContextVar("current_model", default=None)


def model_reference(service):
    return {
        "id": service.id,
        "endpoint": digest([service.mode, service.connection.base_url]),
        "provider": service.connection.provider,
        "model": service.connection.model,
    }


def user_model(db, config, user):
    if not config.model_services:
        return None
    with db.engine.connect() as conn:
        value = conn.execute(
            select(settings.c.data).where(settings.c.key == "model-user:" + user)
        ).scalar_one_or_none()
    identifier = value.get("id") if value else config.default_model_service
    service = next((item for item in config.model_services if item.id == identifier), None)
    if service is None:
        service = next(
            item for item in config.model_services if item.id == config.default_model_service
        )
    return model_reference(service)


@contextmanager
def use_model(reference):
    token = current_model.set(reference)
    try:
        yield
    finally:
        current_model.reset(token)


def selected_settings(config):
    reference = current_model.get()
    if reference is None:
        return config
    if not any(
        item.connection.provider == reference["provider"]
        and item.connection.model == reference["model"]
        and (
            "endpoint" not in reference
            or model_reference(item)["endpoint"] == reference["endpoint"]
        )
        for item in config.model_services
    ):
        raise DomainError(
            "MODEL_UNAVAILABLE", "此任务使用的模型配置已变更，请恢复原配置后再继续。", 503
        )
    return replace(config, provider=reference["provider"], model=reference["model"])


def capture_model(conn, run_id):
    reference = current_model.get()
    if reference is not None:
        conn.execute(settings.insert().values(key="model-run:" + run_id, data=reference.copy()))


def model_fingerprint(value):
    reference = current_model.get()
    return digest([value, reference]) if reference else value


def same_model(conn, run_id):
    reference = conn.execute(
        select(settings.c.data).where(settings.c.key == "model-run:" + run_id)
    ).scalar_one_or_none()
    return reference == current_model.get()


def bind_run_model(function):
    """Restore the model selected at submission, including after a service restart."""

    @wraps(function)
    async def bound(self, run, *args, **kwargs):
        run_id = (
            run if isinstance(run, str) else (run["id"] if isinstance(run, dict) else run.run_id)
        )
        db = self.db if hasattr(self, "db") else self.p.db
        with db.engine.connect() as conn:
            reference = conn.execute(
                select(settings.c.data).where(settings.c.key == "model-run:" + run_id)
            ).scalar_one_or_none()
        with use_model(reference):
            return await function(self, run, *args, **kwargs)

    return bound
