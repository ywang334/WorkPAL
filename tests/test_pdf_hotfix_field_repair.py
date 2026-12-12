"""Exercise the standalone field repair against saved LAN-like diagnostics."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1] / 'tests/fixtures/legacy-deployment'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fix = load('field_fix_test', ROOT / 'fix-hostconfig.py')
install = load('installer_test', ROOT / 'install.py')
mount_fix = load('mount_field_fix_test', ROOT / 'fix-mount-order.py')


@pytest.fixture
def scene(tmp_path):
    media, target = tmp_path / 'media', tmp_path / 'deployment'
    backup = target / 'backups/hotfix-20261210-failed'
    media.mkdir()
    backup.mkdir(parents=True)
    source = (ROOT / 'install.py').read_text()
    assert fix.HELPER in source
    source = source.replace(fix.HELPER, '').replace(
        "host_config_equal(candidate['HostConfig'], old['HostConfig'])",
        "candidate['HostConfig'] == old['HostConfig']")
    (media / 'install.py').write_text(source)
    (media / 'MANIFEST.json').write_text('{}')
    (media / 'SHA256SUMS').write_text(''.join(install.sha(media / name) + '  ' + name + '\n'
                                            for name in ('install.py', 'MANIFEST.json')))
    old = {'Id': 'old', 'State': {'Running': True}, 'HostConfig': {'Memory': 100, 'OomKillDisable': None}}
    candidate = {'Id': 'new', 'State': {'Running': False, 'Status': 'created'},
                 'HostConfig': {'Memory': 100, 'OomKillDisable': False}}
    state = {'target': str(target), 'socket': 'unix:///fake.sock', 'phase': 'rolled-back',
             'files_started': False, 'old_id': 'old', 'new_id': 'new', 'old_inspect': copy.deepcopy(old)}
    (backup / 'state.json').write_text(json.dumps(state))
    backend = SimpleNamespace(media=media, pending=target / 'backups/PENDING')
    backend.inspect = lambda name: old if name == install.NAME else candidate
    backend.verify_media = lambda: install.Installer.verify_media(backend)
    return SimpleNamespace(media=media, backup=backup, state=state, old=old, candidate=candidate,
                           backend=backend, factory=lambda *args: backend, source=source)


def test_field_patch_updates_one_hash_and_preserves_backup(scene):
    original_sums = (scene.media / 'SHA256SUMS').read_text()
    fix.repair(scene.media, scene.backup, scene.factory)
    assert (scene.media / 'install.py').read_text() == (ROOT / 'install.py').read_text()
    scene.backend.verify_media()
    evidence, = scene.backup.glob('hostconfig-fix-*')
    assert (evidence / 'install.py').read_text() == scene.source
    assert (evidence / 'SHA256SUMS').read_text() == original_sums
    assert (scene.media / 'SHA256SUMS').read_text().splitlines()[1:] == original_sums.splitlines()[1:]
    with pytest.raises(RuntimeError, match='已修正'):
        fix.repair(scene.media, scene.backup, scene.factory)


def test_field_patch_accepts_dot_relative_manifest_path(scene):
    path = scene.media / 'SHA256SUMS'
    path.write_text(path.read_text().replace('  install.py\n', '  ./install.py\n'))
    fix.repair(scene.media, scene.backup, scene.factory)
    scene.backend.verify_media()


def test_field_patch_rejects_duplicate_entries_before_any_write(scene):
    path = scene.media / 'SHA256SUMS'
    original = path.read_text()
    duplicate = original + original.splitlines(keepends=True)[0]
    path.write_text(duplicate)
    with pytest.raises(RuntimeError, match='条目数量异常：2'):
        fix.repair(scene.media, scene.backup, scene.factory)
    assert path.read_text() == duplicate
    assert (scene.media / 'install.py').read_text() == scene.source
    assert not list(scene.backup.glob('hostconfig-fix-*'))


def test_field_patch_restores_both_files_if_post_write_validation_fails(scene):
    path = scene.media / 'SHA256SUMS'
    original = path.read_bytes()
    verify = scene.backend.verify_media
    calls = []

    def corrupt_written_separator():
        calls.append(True)
        if len(calls) == 2:
            path.write_text(path.read_text().replace('  install.py', ' install.py'))
        verify()

    scene.backend.verify_media = corrupt_written_separator
    with pytest.raises(ValueError, match='not enough values to unpack'):
        fix.repair(scene.media, scene.backup, scene.factory)
    assert len(calls) == 2
    assert path.read_bytes() == original
    assert (scene.media / 'install.py').read_text() == scene.source
    verify()


def test_mount_field_repair_updates_only_install_entry_and_keeps_backup(scene):
    script = scene.media / 'install.py'
    source = script.read_text()
    for who in ('candidate', 'old'):
        expression = "[(m['Source'], m['Destination'], m['RW']) for m in " + who + "['Mounts']]"
        source = source.replace('sorted(' + expression + ')', expression)
    script.write_text(source)
    sums = scene.media / 'SHA256SUMS'
    previous = sums.read_text().splitlines()
    previous[0] = install.sha(script) + '  install.py'
    original_sums = '\n'.join(previous) + '\n'
    sums.write_text(original_sums)
    mount_fix.repair(scene.media)
    assert script.read_text() == scene.source
    scene.backend.verify_media()
    assert sums.read_text().splitlines()[1:] == previous[1:]
    backup, = scene.media.parent.glob('mount-order-before-*')
    assert (backup / 'install.py').read_text() == source
    assert (backup / 'SHA256SUMS').read_text() == original_sums
    with pytest.raises(RuntimeError, match='已修正'):
        mount_fix.repair(scene.media)


@pytest.mark.parametrize('case', ['true', 'memory', 'original-drift', 'running-candidate', 'pending',
                                'tampered-media', 'files-started', 'wrong-phase'])
def test_field_patch_refuses_unsafe_or_unknown_scene(scene, case):
    if case == 'true':
        scene.candidate['HostConfig']['OomKillDisable'] = True
    elif case == 'memory':
        scene.candidate['HostConfig']['Memory'] = 200
    elif case == 'original-drift':
        scene.old['HostConfig']['Memory'] = 300
    elif case == 'running-candidate':
        scene.candidate['State']['Running'] = True
    elif case == 'pending':
        scene.backend.pending.touch()
    elif case == 'tampered-media':
        (scene.media / 'MANIFEST.json').write_text('{"tampered":true}')
    elif case == 'files-started':
        scene.state['files_started'] = True
    else:
        scene.state['phase'] = 'complete'
    (scene.backup / 'state.json').write_text(json.dumps(scene.state))
    sums = (scene.media / 'SHA256SUMS').read_bytes()
    with pytest.raises(RuntimeError):
        fix.repair(scene.media, scene.backup, scene.factory)
    assert (scene.media / 'install.py').read_text() == scene.source
    assert (scene.media / 'SHA256SUMS').read_bytes() == sums
    assert not list(scene.backup.glob('hostconfig-fix-*'))
