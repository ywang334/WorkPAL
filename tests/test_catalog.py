"""Legacy filesystem import and built-in catalog compatibility after account migration."""
from pathlib import Path

from packages.adapters.catalog import move_skill, read_catalog, register_skill
from packages.adapters.office_resources import ResourceService
from packages.adapters.platform_store import Platform
from packages.adapters.storage import Store, chat_sessions
from packages.contracts.api import SkillRegistration
from packages.contracts.common import now, uid

ROOT = Path(__file__).resolve().parents[1] / "catalog"


def test_catalog_reflects_protected_runtime_agents_and_tools():
    catalog = read_catalog(ROOT)
    from typing import get_args

    from packages.contracts.detail import Role as DetailRole
    from packages.contracts.hardware import Role as HardwareRole
    from packages.contracts.requirements import Role
    from packages.contracts.software import Role as SoftwareRole
    from packages.contracts.strategy import Role as StrategyRole
    assert {a.name for a in catalog.agents} == {'reception', 'monitor', 'control', 'office', 'st-code', *get_args(Role), *get_args(StrategyRole), *get_args(HardwareRole), *get_args(DetailRole), *get_args(SoftwareRole)}
    assert all(a.tools == [] for a in catalog.agents if a.name.startswith('requirements-'))
    assert next(a for a in catalog.agents if a.name == 'st-code').tools == []
    assert all(a.tools == [] for a in catalog.agents if a.name.startswith('strategy-'))
    assert all(a.tools == [] for a in catalog.agents if a.name.startswith('hardware-'))
    assert all(a.tools == [] for a in catalog.agents if a.name.startswith('detail-'))
    assert all(a.tools == [] for a in catalog.agents if a.name.startswith('software-'))
    assert {t.name for t in catalog.tools} == {'get_recent_window', 'calculate_metrics', 'detect_state', 'get_tuning_context'}
    assert next(s for s in catalog.skills if s.name == 'pid-tuning').agents == ['control']


def test_legacy_skill_import_preserves_file_and_assigns_admin(tmp_path):
    catalog = tmp_path / 'catalog'
    request = SkillRegistration(schema_version='1.0', title='原有技能', description='迁移前的流程', triggers=['原有流程'], instructions='保留这些步骤。')
    skill = register_skill(catalog, request)
    path = catalog / '.opencode/skills' / skill.name / 'SKILL.md'
    original = path.read_bytes()
    db = Store(tmp_path / 'state')
    try:
        p = Platform(db, catalog)
        user = p.initialize_admin('admin', '管理员', 'migration-test-password')
        service = ResourceService(p)
        imported = service.get('legacy-' + skill.name, user['id'])
        assert imported.owner_id == user['id'] and imported.visibility == 'private'
        assert '保留这些步骤' in imported.content.instructions
        assert path.read_bytes() == original
        service.update(imported.id, user['id'], {**imported.content.model_dump(), 'title': '修改后的标题'})
        p.import_legacy(user['id'])
        assert service.get(imported.id, user['id']).content.title == '修改后的标题'
    finally:
        db.close()


def test_legacy_chat_migrates_once(tmp_path):
    db = Store(tmp_path / 'state')
    try:
        session_id = uid()
        with db.engine.begin() as c:
            c.execute(chat_sessions.insert().values(id=session_id, user_id='local-developer', title='旧对话', created_at=now()))
        platform = Platform(db, tmp_path / 'catalog')
        user = platform.initialize_admin('admin', '管理员', 'migration-test-password')
        with db.engine.connect() as c:
            assert c.execute(chat_sessions.select()).mappings().one()['user_id'] == user['id']
        platform.import_legacy(user['id'])
    finally:
        db.close()


def test_archived_legacy_skill_stays_archived(tmp_path):
    catalog = tmp_path / 'catalog'
    skill = register_skill(catalog, SkillRegistration(schema_version='1.0', title='归档流程', description='旧流程', triggers=['归档'], instructions='已归档。'))
    move_skill(catalog, skill.name)
    db = Store(tmp_path / 'state')
    try:
        p = Platform(db, catalog)
        user = p.initialize_admin('admin', '管理员', 'migration-test-password')
        imported = ResourceService(p).get('legacy-' + skill.name, user['id'])
        assert imported.archived
    finally:
        db.close()


def test_requirement_skills_are_protected_runtime_assets(tmp_path):
    import pytest

    from packages.adapters.catalog import PROTECTED_SKILLS, move_skill
    from packages.domain.core import DomainError
    for name in ['control-requirement-schema','lifecycle-scenario-coverage','engineering-evidence']:
        assert name in PROTECTED_SKILLS
        assert not next(s for s in read_catalog(ROOT).skills if s.name==name).deletable
        with pytest.raises(DomainError,match='不可删除'):
            move_skill(tmp_path,name)
