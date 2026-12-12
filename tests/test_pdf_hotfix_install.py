"""Stateful Docker substitute: backups, failure recovery and data-preserving rollback."""
import copy
import importlib.util
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'tests/fixtures/legacy-deployment/install.py'
spec = importlib.util.spec_from_file_location('pdf_hotfix_install', SCRIPT)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class FakeInstaller(module.Installer):
    def __init__(self, root, failure=None):
        self.media, self.target = root / 'media', root / 'deployment'
        self.endpoint = 'unix:///test-docker.sock'
        self.backup, self.state, self.failure = None, {}, failure
        self.pending = self.target / 'backups/HOTFIX-20261210-PENDING'
        self.events = []
        for name in ('config', 'data/var/backend', 'data/catalog', 'source', 'images', 'backups'):
            (self.target / name).mkdir(parents=True, exist_ok=True)
        (self.media / 'payload/source').mkdir(parents=True)
        (self.media / 'images').mkdir()
        self.manifest = {'files': ['source/app.py'], 'image': 'app:new', 'image_id': 'sha256:new'}
        (self.target / 'source/app.py').write_text('OLD')
        (self.target / 'deploy.sh').write_text('IMAGE=opencode-agent-demo:20261206-intranet-amd64\ndocker_cli run -e PYTHONPATH=/app image\n')
        (self.target / 'config/demo.env').write_text('VLLM_MODEL=old\nSITE_VALUE=keep-this\n')
        (self.target / 'images/offline-images.tar.gz').write_bytes(b'old-image')
        (self.target / 'images/APP-IMAGE-ID').write_text('sha256:old\n')
        (self.target / 'images/SHA256SUMS').write_text('old')
        (self.target / 'RELEASE-SHA256SUMS').write_text('old  source/app.py\n')
        (self.media / 'payload/source/app.py').write_text('NEW')
        (self.media / 'images/offline-images.tar.gz').write_bytes(b'new-image')
        with sqlite3.connect(str(self.target / 'data/var/backend/demo.db')) as db:
            db.execute('CREATE TABLE office_resource (id TEXT, published_version INTEGER, draft TEXT)')
            for identifier in module.GENERAL:
                db.execute('INSERT INTO office_resource VALUES (?,?,?)', (identifier, 1, '{}'))
            db.execute('CREATE TABLE preserved (value TEXT)')
            db.execute("INSERT INTO preserved VALUES ('before')")
        self.containers = {'old': {'Id': 'old', 'Name': '/opencode-agent-demo', 'Image': 'sha256:old',
                                  'State': {'Running': True}, 'Mounts': [],
                                  'Config': {'Image': 'old', 'Env': ['SITE_VALUE=keep-this', 'VLLM_MODEL=old'],
                                             'Labels': {'site': 'preserved'}, 'Cmd': ['serve']},
                                  'HostConfig': {'NetworkMode': 'host', 'RestartPolicy': {'Name': 'unless-stopped'},
                                                 'Memory': 123456, 'LogConfig': {'Type': 'json-file'}}}}

    def check(self):
        self.guard()
        return self.inspect('old')

    def inspect(self, name, optional=False):
        for value in self.containers.values():
            if value['Id'] == name or value['Name'].lstrip('/') == name:
                return copy.deepcopy(value)
        if optional:
            return None
        raise RuntimeError('missing fake container ' + name)

    def guard(self):
        self.events.append('guard')
        if self.failure == 'race' and self.events.count('guard') >= 3:
            raise RuntimeError('task appeared after stop')

    def prepare_image(self, old):
        self.events.append('prepare-image')
        return 'sha256:new'

    def selfcheck(self, image):
        self.events.append('selfcheck')
        if self.failure == 'selfcheck':
            raise RuntimeError('selfcheck failed')

    def api_create(self, config, name):
        if self.failure == 'create':
            raise RuntimeError('create failed')
        value = copy.deepcopy(self.containers['old'])
        value.update(Id='new', Name='/' + name, Image=config['Image'], State={'Running': False})
        value['Config'] = {k: v for k, v in config.items() if k != 'HostConfig'}
        value['HostConfig'] = config['HostConfig']
        if self.failure == 'drift':
            value['HostConfig'] = {**value['HostConfig'], 'Memory': 0}
        elif self.failure in ('oom-default', 'oom-disabled'):
            value['HostConfig'] = {**value['HostConfig'], 'OomKillDisable': self.failure == 'oom-disabled'}
        self.containers['new'] = value
        return 'new'

    def docker(self, *args, **kwargs):
        self.events.append('docker:' + args[0])
        if args[0] in ('stop', 'start'):
            self.containers[args[-1]]['State']['Running'] = args[0] == 'start'
            if args[0] == 'start' and args[-1] == 'new':
                with sqlite3.connect(str(self.target / 'data/var/backend/demo.db')) as db:
                    db.execute("INSERT INTO preserved VALUES ('after')")
                    db.execute('UPDATE office_resource SET published_version=2')
        elif args[0] == 'rename':
            self.containers[args[1]]['Name'] = '/' + args[2]
        elif args[0] == 'exec' and self.failure == 'running-selfcheck':
            raise RuntimeError('running selfcheck failed')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    def install_files(self):
        super().install_files()
        if self.failure == 'files':
            raise RuntimeError('failure after file mutation')

    def wait_live(self, ident):
        assert self.containers[ident]['State']['Running']
        if ident == 'new' and self.failure == 'health':
            raise RuntimeError('new service unhealthy')


@pytest.mark.parametrize('failure', ['selfcheck', 'create', 'drift', 'oom-disabled', 'race', 'files', 'health', 'running-selfcheck'])
def test_failed_install_restores_original_service_and_files(tmp_path, failure):
    installer = FakeInstaller(tmp_path, failure)
    with pytest.raises(RuntimeError):
        installer.apply()
    assert installer.containers['old']['State']['Running']
    assert installer.containers['old']['Name'] == '/opencode-agent-demo'
    assert (installer.target / 'source/app.py').read_text() == 'OLD'
    assert 'SITE_VALUE=keep-this' in (installer.target / 'config/demo.env').read_text()
    assert not installer.pending.exists()
    if 'new' in installer.containers:
        assert not installer.containers['new']['State']['Running']
    assert not any('lychee' in event or 'vllm' in event for event in installer.events)


@pytest.mark.parametrize('old', [{}, {'OomKillDisable': None}, {'OomKillDisable': False}])
@pytest.mark.parametrize('new', [{}, {'OomKillDisable': None}, {'OomKillDisable': False}])
def test_oom_default_equivalence_without_mutation(old, new):
    before = copy.deepcopy((old, new))
    assert module.host_config_equal(old, new)
    assert (old, new) == before


@pytest.mark.parametrize('value', [None, False, 0, 1, 'false', 'true'])
def test_oom_disable_change_is_rejected(value):
    assert not module.host_config_equal({'OomKillDisable': True}, {'OomKillDisable': value})
    assert not module.host_config_equal({'OomKillDisable': value}, {'OomKillDisable': True})
    assert module.host_config_equal({'OomKillDisable': True}, {'OomKillDisable': True})


@pytest.mark.parametrize('field', ['Memory', 'DeviceRequests', 'Binds', 'RestartPolicy'])
def test_oom_normalization_preserves_other_guards(field):
    assert not module.host_config_equal({field: 'before'}, {field: 'after', 'OomKillDisable': False})


def test_apply_accepts_materialized_oom_default_and_retains_rollback(tmp_path):
    installer = FakeInstaller(tmp_path, 'oom-default')
    installer.containers['old']['HostConfig']['OomKillDisable'] = None
    installer.apply()
    assert installer.state['phase'] == 'complete'
    assert installer.containers['new']['HostConfig']['OomKillDisable'] is False
    installer.rollback()
    assert installer.containers['old']['State']['Running']
    assert installer.containers['old']['HostConfig']['OomKillDisable'] is None


def test_oom_disabled_drift_never_stops_original(tmp_path):
    installer = FakeInstaller(tmp_path, 'oom-disabled')
    with pytest.raises(RuntimeError, match='HostConfig'):
        installer.apply()
    assert 'docker:stop' not in installer.events
    assert not installer.state.get('files_started')


@pytest.mark.parametrize('change', ['order', 'source', 'destination', 'readonly', 'missing', 'duplicate'])
def test_mount_order_is_ignored_but_actual_changes_abort_before_stop(tmp_path, change):
    installer = FakeInstaller(tmp_path)
    installer.containers['old']['Mounts'] = [
        {'Source': '/site/data', 'Destination': '/app/var', 'RW': True},
        {'Source': '/site/catalog', 'Destination': '/app/.opencode', 'RW': True},
    ]
    create = installer.api_create

    def create_with_changed_mounts(config, name):
        ident = create(config, name)
        mounts = installer.containers[ident]['Mounts']
        mounts.reverse()
        if change == 'source':
            mounts[0]['Source'] = '/different/data'
        elif change == 'destination':
            mounts[0]['Destination'] = '/different/target'
        elif change == 'readonly':
            mounts[0]['RW'] = False
        elif change == 'missing':
            mounts.pop()
        elif change == 'duplicate':
            mounts.append(copy.deepcopy(mounts[0]))
        return ident

    installer.api_create = create_with_changed_mounts
    if change == 'order':
        installer.apply()
        assert installer.state['phase'] == 'complete'
        installer.rollback()
        assert installer.containers['old']['State']['Running']
    else:
        with pytest.raises(RuntimeError, match='候选挂载不符'):
            installer.apply()
        assert 'docker:stop' not in installer.events
        assert installer.containers['old']['State']['Running']
        assert not installer.state.get('files_started')


def test_success_and_rollback_preserve_new_data_and_runtime_customization(tmp_path):
    installer = FakeInstaller(tmp_path)
    installer.apply()
    assert installer.state['phase'] == 'complete'
    assert not installer.containers['old']['State']['Running']
    new = installer.containers['new']
    assert new['HostConfig']['Memory'] == 123456
    assert new['Config']['Labels']['site'] == 'preserved'
    assert 'OFFICE_MAX_FILE_BYTES=52428800' in new['Config']['Env']
    assert 'VLLM_MODEL=old' in new['Config']['Env']
    assert (installer.backup / 'state-before.tar.gz').exists()
    installer.rollback()
    with installer.db() as db:
        assert db.execute('SELECT value FROM preserved').fetchall() == [('before',), ('after',)]
        assert db.execute('SELECT published_version FROM office_resource').fetchall() == [(1,), (1,)]
    assert installer.containers['old']['State']['Running']
    assert not installer.containers['new']['State']['Running']


def test_manual_rollback_refuses_later_model_configuration_changes(tmp_path):
    installer = FakeInstaller(tmp_path)
    installer.apply()
    (installer.target / 'config/demo.env').write_text('VLLM_MODEL=later-model\n')
    with pytest.raises(RuntimeError, match='安装后文件又被修改'):
        installer.rollback()
    assert installer.containers['new']['State']['Running']


def test_partial_backup_failure_never_deletes_original_files(tmp_path, monkeypatch):
    installer = FakeInstaller(tmp_path)
    def fail(*args, **kwargs):
        raise OSError('disk full before backup complete')
    monkeypatch.setattr(module.tarfile, 'open', fail)
    with pytest.raises(OSError):
        installer.apply()
    assert installer.containers['old']['State']['Running']
    assert (installer.target / 'images/offline-images.tar.gz').read_bytes() == b'old-image'
    assert (installer.target / 'source/app.py').read_text() == 'OLD'


def test_env_update_preserves_literal_credentials_and_rejects_duplicates():
    text = 'VLLM_API_KEY=literal$`key\n# keep\nOFFICE_MAX_FILE_BYTES=20971520\n'
    result = module.env_update(text, module.UPDATES)
    assert 'VLLM_API_KEY=literal$`key\n' in result and '# keep\n' in result
    with pytest.raises(RuntimeError):
        module.env_update(text + 'OFFICE_MAX_FILE_BYTES=1\n', module.UPDATES)


def test_rollback_refuses_later_container_replacement(tmp_path):
    installer = FakeInstaller(tmp_path)
    installer.apply()
    installer.containers['new']['Id'] = 'recreated-after-model-switch'
    with pytest.raises(RuntimeError, match='重新创建'):
        installer.rollback()
    assert installer.containers['new']['State']['Running']
    assert (installer.target / 'source/app.py').read_text() == 'NEW'


def test_launcher_executable_mode_survives_atomic_update(tmp_path):
    installer = FakeInstaller(tmp_path)
    (installer.target / 'deploy.sh').chmod(0o755)
    installer.apply()
    assert (installer.target / 'deploy.sh').stat().st_mode & 0o777 == 0o755
