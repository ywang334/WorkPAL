#!/usr/bin/env python3
"""One-time field repair: python3 fix-hostconfig.py MEDIA FAILED_BACKUP."""
import copy
import fcntl
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


HELPER = '''def host_config_equal(left, right):
    """Docker may materialize an unset OomKillDisable as False on create."""
    normalized = []
    for original in (left, right):
        value = original.get('OomKillDisable')
        if value is not None and type(value) is not bool:
            return False
        config = copy.deepcopy(original)
        config['OomKillDisable'] = False if value is None else value
        normalized.append(config)
    return normalized[0] == normalized[1]


'''


def repair(media, backup, installer_class=None):
    media, backup = Path(media).resolve(), Path(backup).resolve()
    spec = importlib.util.spec_from_file_location('field_install', media / 'install.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    require = module.require
    state = json.loads((backup / 'state.json').read_text(encoding='utf-8'))
    target = Path(state['target']).resolve()
    require(backup.parent == target / 'backups', '备份不属于目标部署目录')
    installer = (installer_class or module.Installer)(media, target, state['socket'])
    with open(target / 'backups/.hotfix-20261210.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(state['phase'] == 'rolled-back' and not state.get('files_started'), '现场阶段不符，停止')
        require(not installer.pending.exists(), '有未完成安装，停止')
        old = installer.inspect(module.NAME)
        candidate = installer.inspect(state['new_id'])
        saved = state['old_inspect']['HostConfig']
        require(old['Id'] == state['old_id'] and old['State']['Running'], '原容器身份或运行状态不符')
        require(candidate['State']['Status'] == 'created' and not candidate['State']['Running'], '候选状态不符')
        require(old['HostConfig'] == saved, '原容器配置已改变')
        new = candidate['HostConfig']
        missing = object()
        keys = [k for k in set(saved) | set(new) if saved.get(k, missing) != new.get(k, missing)]
        print('原 OomKillDisable:', repr(saved.get('OomKillDisable')), flush=True)
        print('候选 OomKillDisable:', repr(new.get('OomKillDisable')), flush=True)
        require(keys == ['OomKillDisable'], '差异不止 OomKillDisable，停止')
        require(all(h.get('OomKillDisable') is None or h.get('OomKillDisable') is False
                    for h in (saved, new)), '涉及 True 或未知值，停止')
        installer.verify_media()
        script, sums = media / 'install.py', media / 'SHA256SUMS'
        original, manifest = script.read_text(), sums.read_text()
        before = "candidate['HostConfig'] == old['HostConfig']"
        after = "host_config_equal(candidate['HostConfig'], old['HostConfig'])"
        require(original.count(before) == 1 and 'def host_config_equal(' not in original,
                '脚本已修正或版本不符；未修改')
        require(original.count('def clone_config(') == 1, '找不到唯一插入位置')
        updated = original.replace('def clone_config(', HELPER + 'def clone_config(').replace(before, after)
        compile(updated, str(script), 'exec')
        lines = manifest.splitlines()
        matches = [i for i, line in enumerate(lines)
                   if line.split()[1:] in (['install.py'], ['./install.py'])]
        print('install.py 校验条目数量:', len(matches), flush=True)
        require(len(matches) == 1, 'install.py 校验条目数量异常：' + str(len(matches)))
        evidence = Path(tempfile.mkdtemp(prefix='hostconfig-fix-', dir=str(backup)))
        for path in (script, sums):
            shutil.copy2(path, evidence / path.name)
        try:
            module.atomic(script, updated)
            lines[matches[0]] = module.sha(script) + chr(32) * 2 + 'install.py'
            module.atomic(sums, chr(10).join(lines) + chr(10))
            installer.verify_media()
        except BaseException:
            module.atomic(script, original)
            module.atomic(sums, manifest)
            print('本次修正失败，已恢复 install.py 和 SHA256SUMS；未启停容器。', flush=True)
            raise
        print('修正完成；备份：' + str(evidence))
        print('未启停任何容器。现在按 01 文档 D 节重新 apply，再 verify。')


if __name__ == '__main__':
    if len(sys.argv) != 3 or os.geteuid() != 0:
        sys.exit('用法：sudo python3 fix-hostconfig.py MEDIA 本次失败的备份目录')
    try:
        repair(sys.argv[1], sys.argv[2])
    except Exception as error:
        sys.exit('停止：' + str(error))
