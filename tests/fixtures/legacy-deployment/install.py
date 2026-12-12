#!/usr/bin/env python3
"""Offline application hotfix, Python 3.8+, no third-party host dependencies."""
import argparse
import copy
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from urllib.parse import quote

NAME = 'opencode-agent-demo'
VERSION = '20261210'
GENERAL = ('builtin-agent-general-assistant', 'builtin-skill-general-assistant')
UPDATES = {'OFFICE_MAX_FILE_BYTES': '52428800', 'OFFICE_TASK_TIMEOUT_SECONDS': '900', 'PYTHONPATH': '/app'}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def atomic(path, text):
    path = Path(path)
    temporary = path.with_name(path.name + '.hotfix-tmp')
    require(not path.is_symlink() and not temporary.is_symlink(), '拒绝配置符号链接：' + str(path))
    with open(temporary, 'w', encoding='utf-8') as stream:
        os.chmod(temporary, path.stat().st_mode & 0o777 if path.exists() else 0o600)
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def env_update(text, updates):
    require('\r' not in text, '环境文件含 CRLF；先备份并转成 LF。')
    seen, lines = set(), []
    for line in text.splitlines():
        key = line.split('=', 1)[0]
        if key in updates:
            require(key not in seen, '环境配置存在重复字段：' + key)
            seen.add(key)
            line = key + '=' + updates[key]
        lines.append(line)
    lines += [key + '=' + value for key, value in updates.items() if key not in seen]
    return '\n'.join(lines) + '\n'


def host_config_equal(left, right):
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


def clone_config(old, image, updates):
    config = copy.deepcopy(old['Config'])
    env = dict(item.split('=', 1) for item in config.get('Env', []) if '=' in item)
    env.update(updates)
    config['Env'] = [key + '=' + value for key, value in env.items()]
    config['Image'] = image
    config['Labels'] = {**(config.get('Labels') or {}), 'io.opencode-demo.hotfix': VERSION}
    config['HostConfig'] = copy.deepcopy(old['HostConfig'])
    return config


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('localhost', timeout=30)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Installer:
    def __init__(self, media, target, endpoint=None):
        self.media, self.target = Path(media).resolve(), Path(target).resolve()
        self.manifest = json.loads((self.media / 'MANIFEST.json').read_text())
        self.backup, self.state = None, {}
        self.pending = self.target / 'backups/HOTFIX-20261210-PENDING'
        choices = [shutil.which('docker'), str(self.target / '.tools/docker/docker'),
                   '/opt/lycheerag-host/docker-28.5.2/docker', '/opt/opencode-demo-docker/28.5.2/docker']
        self.binary = next((p for p in choices if p and os.access(p, os.X_OK)), None)
        require(self.binary, '找不到 Docker CLI；按 01-安装与回退.md 的 Docker CLI 段落操作。')
        self.endpoint = endpoint
        if not endpoint:
            endpoints = [os.environ.get('DOCKER_HOST', 'unix:///var/run/docker.sock'),
                         'unix:///run/lycheerag/docker.sock']
            matches = []
            for value in dict.fromkeys(endpoints):
                self.endpoint = value
                old = self.inspect(NAME, optional=True)
                if old and old.get('Config', {}).get('Labels', {}).get('io.opencode-demo.bundle') == str(self.target):
                    matches.append(value)
            require(len(matches) == 1, '无法唯一定位应用 Docker。运行 00-现场识别.sh，使用 --socket 指定正确的 unix socket。')
            self.endpoint = matches[0]
        require(self.endpoint.startswith('unix://'), '本工具仅支持本机 unix Docker socket。')

    def docker(self, *args, optional=False, stdin=None, timeout=300):
        result = subprocess.run([self.binary, '--host', self.endpoint, *map(str, args)],
                                input=stdin, capture_output=True, text=True, timeout=timeout)
        if self.backup and args[0] != 'inspect':
            with open(self.backup / 'operations.log', 'a') as stream:
                stream.write('docker ' + str(args[0]) + ': ' + str(result.returncode) + '\n')
                stream.write(result.stdout + result.stderr)
        require(optional or result.returncode == 0, 'Docker ' + str(args[0]) + ' 失败；保留备份目录 operations.log。')
        return result

    def inspect(self, name, optional=False):
        result = self.docker('inspect', name, optional=optional, timeout=15)
        return json.loads(result.stdout)[0] if result.returncode == 0 else None

    def save(self, phase):
        self.state['phase'] = phase
        atomic(self.backup / 'state.json', json.dumps(self.state, ensure_ascii=False, indent=2))

    def verify_media(self):
        for line in (self.media / 'SHA256SUMS').read_text().splitlines():
            checksum, relative = line.split('  ', 1)
            path = self.media / relative
            require(path.resolve().is_relative_to(self.media) if hasattr(path, 'is_relative_to')
                    else os.path.commonpath([str(path.resolve()), str(self.media)]) == str(self.media), '介质路径越界')
            require(not path.is_symlink() and path.is_file() and sha(path) == checksum, '介质校验失败：' + relative)

    def db(self):
        path = self.target / 'data/var/backend/demo.db'
        require(path.is_file(), '未找到原数据库；禁止初始化新库。')
        return sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15)

    def guard(self):
        with self.db() as db:
            require(db.execute('SELECT version_num FROM alembic_version').fetchall() == [('0012',)],
                    '仅支持已升级到 20261206/数据库 0012 的部署。')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ('office_execution', 'st_code_run', 'requirements_record', 'strategy_record',
                          'hardware_record', 'detail_record', 'software_record'):
                if table in tables:
                    require(db.execute('SELECT count(*) FROM ' + table + " WHERE status IN ('queued','running')").fetchone()[0] == 0,
                            table + ' 仍有排队/运行任务。请在网页等待结束或明确取消，不要直接改数据库。')
            for table in ('runs', 'tuning_runs'):
                if table in tables:
                    require(db.execute('SELECT count(*) FROM ' + table + ' WHERE active=1').fetchone()[0] == 0,
                            table + ' 仍有活动任务。')
            require(db.execute('SELECT count(*) FROM platform_user WHERE is_admin=1 AND disabled=0').fetchone()[0] > 0,
                    '原管理员状态不符。')

    def catalog(self):
        with self.db() as db:
            return [list(row) for row in db.execute(
                'SELECT id,published_version,draft FROM office_resource WHERE id IN (?,?)', GENERAL)]

    def check(self):
        self.verify_media()
        require(self.target.is_dir() and self.target != self.media and self.target not in self.media.parents
                and self.media not in self.target.parents, '介质和部署目录必须分开。')
        for relative in ('config', 'config/demo.env', 'config/model-services.json', 'data', 'data/var',
                         'data/catalog', 'backups', 'deploy.sh', 'source', 'build', 'runtime', 'images'):
            require(not (self.target / relative).is_symlink(), '不支持部署路径符号链接：' + relative)
        old = self.inspect(NAME)
        require(old['Config'].get('Labels', {}).get('io.opencode-demo.offline') == '1'
                and old['Config']['Labels'].get('io.opencode-demo.bundle') == str(self.target), '应用归属不符。')
        require(old['State'].get('Running'), '原应用未运行；先按故障手册恢复或检查现场状态。')
        require(old['HostConfig'].get('NetworkMode') == 'host', '本补丁要求原应用为 host 网络。')
        expected = {'/app/var': str(self.target / 'data/var'), '/app/.opencode': str(self.target / 'data/catalog')}
        mounts = {m['Destination']: m for m in old.get('Mounts', [])}
        for dest, source in expected.items():
            require(dest in mounts and mounts[dest]['Source'] == source and mounts[dest]['RW'], '持久化挂载不符：' + dest)
        require(all(m['Type'] == 'bind' for m in mounts.values()), '存在匿名或命名卷，停止以免遗漏现场数据。')
        require(not any(m['Destination'] == '/app' or m['Destination'].startswith('/app/packages')
                        or m['Destination'].startswith('/app/apps') or m['Destination'].startswith('/opt/venv')
                        for m in mounts.values()), '代码或依赖被外部挂载覆盖，需核对定制部署。')
        require(old['Config'].get('Entrypoint') == ['python', '/opt/deploy/runtime.py']
                and old['Config'].get('Cmd') == ['serve'], '原容器使用了定制入口，请先核对。')
        self.guard()
        # Check only files this patch will replace; other site adaptations are kept.
        for relative, checksum in self.manifest['baseline_files'].items():
            path = self.target / relative
            require(not any(p.is_symlink() for p in path.parents if p != self.target and self.target in p.parents),
                    '待替换文件的父目录是符号链接：' + relative)
            require(path.is_file() and not path.is_symlink() and sha(path) == checksum,
                    '现场待替换文件与 20261206 基线不同：' + relative + '；未覆盖，请保留差异。')
        require('IMAGE=opencode-agent-demo:20261206-intranet-amd64' in (self.target / 'deploy.sh').read_text(),
                'deploy.sh 的应用版本不是 20261206。现场 PYTHONPATH 修改可以保留。')
        env_update((self.target / 'config/demo.env').read_text(), UPDATES)
        needed = 512 * 1024 * 1024
        for directory in (self.target / 'data', self.target / 'config', self.target / 'images', self.media / 'payload'):
            for parent, dirs, files in os.walk(directory, followlinks=False):
                needed += sum((Path(parent) / name).lstat().st_size for name in files)
        require(shutil.disk_usage(self.target).free > needed,
                '部署磁盘空间不足；预计至少需要 %.2f GiB 空闲用于备份和替换。' % (needed / 1024**3))
        print('基线、数据库和活动任务检查通过；Docker=' + self.endpoint, flush=True)
        return old

    def api_create(self, config, name):
        connection = UnixConnection(self.endpoint[7:])
        try:
            connection.request('GET', '/version')
            response = connection.getresponse()
            require(response.status == 200, '无法查询 Docker API 版本。')
            version = json.loads(response.read())['ApiVersion']
            payload = json.dumps(config).encode()
            connection.request('POST', '/v' + version + '/containers/create?name=' + quote(name), body=payload,
                               headers={'Content-Type': 'application/json'})
            response = connection.getresponse()
            data = json.loads(response.read())
            require(response.status == 201, '候选容器创建失败；原应用未切换。')
            return data['Id']
        finally:
            connection.close()

    def prepare_image(self, old):
        if old['Image'] == self.manifest['baseline_image_id']:
            self.docker('load', '-i', self.media / 'images/offline-images.tar.gz', timeout=600)
            image = self.inspect(self.manifest['image'])
            require(image['Id'] == self.manifest['image_id'], '导入镜像 ID 不符。')
            return self.manifest['image_id']
        expected = {'/app/' + p[len('source/'):]: h for p, h in self.manifest['baseline_files'].items()
                    if p.startswith('source/')}
        script = ('import json,hashlib,sys; from pathlib import Path; expected=json.load(sys.stdin); '
                  'bad=[p for p,h in expected.items() if not Path(p).is_file() or hashlib.sha256(Path(p).read_bytes()).hexdigest()!=h]; '
                  'print("image baseline mismatches:",bad); sys.exit(bool(bad))')
        self.docker('run', '--rm', '-i', '--pull=never', '--network=none', '--entrypoint', 'python',
                    old['Image'], '-c', script, stdin=json.dumps(expected))
        print('现场镜像 ID 不同：在当前准确镜像上断网构建补丁层，保留其他镜像内容。', flush=True)
        result = subprocess.run([self.binary, '--host', self.endpoint, 'build', '--pull=false', '--network=none',
                                 '--build-arg', 'BASE_IMAGE=' + old['Image'], '-t', self.manifest['image'],
                                 str(self.media / 'rebase')], env={**os.environ, 'DOCKER_BUILDKIT': '0'},
                                capture_output=True, text=True, timeout=600)
        (self.backup / 'build.log').write_text(result.stdout + result.stderr)
        require(result.returncode == 0, '断网构建失败；原应用未停止，查看 build.log。')
        return self.inspect(self.manifest['image'])['Id']

    def selfcheck(self, image):
        self.docker('run', '--rm', '--pull=never', '--network=none', '--env', 'PYTHONPATH=/app',
                    '--entrypoint', 'python', image, '/opt/hotfix/selfcheck.py', timeout=240)

    def wait_live(self, ident):
        for _ in range(90):
            old = self.inspect(ident)
            require(old['State'].get('Running'), '候选应用退出；查看 operations.log 和容器日志。')
            status = old['State'].get('Health', {}).get('Status')
            if status == 'healthy':
                return
            time.sleep(2)
        raise RuntimeError('等待容器健康超过 180 秒；检查模型/端口/磁盘，原应用将尝试恢复。')

    def install_files(self):
        for relative in self.manifest['files']:
            src, dst = self.media / 'payload' / relative, self.target / relative
            require(not dst.is_symlink(), '拒绝替换符号链接：' + relative)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        launcher = (self.target / 'deploy.sh').read_text().replace(
            'IMAGE=opencode-agent-demo:20261206-intranet-amd64', 'IMAGE=' + self.manifest['image'])
        # All tool/preflight/application containers inherit the same import path.
        launcher = launcher.replace('docker_cli run ', 'docker_cli run -e PYTHONPATH=/app ')
        atomic(self.target / 'deploy.sh', launcher)
        atomic(self.target / 'config/demo.env', env_update((self.target / 'config/demo.env').read_text(), UPDATES))
        shutil.copy2(self.media / 'images/offline-images.tar.gz', self.target / 'images/offline-images.tar.gz')
        if self.state['new_image'] != self.manifest['image_id']:
            # Preserve the actual rebased image for future load, not the canonical archive.
            saved = self.backup / 'rebased-image.tar'
            self.docker('save', '-o', saved, self.manifest['image'], timeout=600)
            import gzip
            with open(saved, 'rb') as stream, gzip.open(self.target / 'images/offline-images.tar.gz', 'wb', compresslevel=1) as output:
                shutil.copyfileobj(stream, output)
        atomic(self.target / 'images/APP-IMAGE-ID', self.state['new_image'] + '\n')
        atomic(self.target / 'images/IMAGE-MANIFEST.json', json.dumps({
            'release': VERSION, 'image': self.manifest['image'], 'image_id': self.state['new_image'],
            'baseline_image_id': self.state['old_inspect']['Image'],
            'archive_sha256': sha(self.target / 'images/offline-images.tar.gz'),
            'rebased_on_site_image': self.state['new_image'] != self.manifest['image_id'],
        }, indent=2) + '\n')
        atomic(self.target / 'images/SHA256SUMS', sha(self.target / 'images/offline-images.tar.gz') + '  images/offline-images.tar.gz\n')
        manifest = self.target / 'RELEASE-SHA256SUMS'
        hashes = {}
        if manifest.exists():
            for line in manifest.read_text().splitlines():
                digest, relative = line.split('  ', 1)
                hashes[relative] = digest
        for relative in self.state['managed']:
            if relative not in ('RELEASE-SHA256SUMS', 'config/demo.env'):
                hashes[relative] = sha(self.target / relative)
        atomic(manifest, ''.join(hashes[p] + '  ' + p + '\n' for p in sorted(hashes)))
        self.state['installed_hashes'] = {p: sha(self.target / p) for p in self.state['managed']}
        self.save('files-installed')

    def apply(self):
        require(not self.pending.exists(), '有未完成操作；按手册使用 recover，不要重复 apply。')
        old = self.check()
        backups = self.target / 'backups'
        backups.mkdir(mode=0o700, exist_ok=True)
        import tempfile
        self.backup = Path(tempfile.mkdtemp(prefix='hotfix-20261210-', dir=str(backups)))
        self.state = {'target': str(self.target), 'socket': self.endpoint, 'old_id': old['Id'],
                      'old_name': NAME + '-before-20261210-' + self.backup.name[-8:],
                      'candidate_name': NAME + '-candidate-' + self.backup.name[-8:],
                      'old_inspect': old, 'managed': sorted(set(self.manifest['files']) | {
                          'deploy.sh', 'config/demo.env', 'RELEASE-SHA256SUMS', 'images/offline-images.tar.gz',
                          'images/APP-IMAGE-ID', 'images/SHA256SUMS', 'images/IMAGE-MANIFEST.json'})}
        atomic(self.pending, str(self.backup) + '\n')
        self.save('preparing')
        print('备份目录：' + str(self.backup), flush=True)
        try:
            self.state['new_image'] = self.prepare_image(old)
            self.selfcheck(self.state['new_image'])
            desired = clone_config(old, self.state['new_image'], UPDATES)
            self.state['new_id'] = self.api_create(desired, self.state['candidate_name'])
            self.save('candidate-created')
            candidate = self.inspect(self.state['new_id'])
            require(candidate['Config'] == {k: v for k, v in desired.items() if k != 'HostConfig'},
                    '候选 Config 与原配置加指定补丁不同，原应用未停止。')
            require(host_config_equal(candidate['HostConfig'], old['HostConfig']), '候选 HostConfig 漂移，原应用未停止。')
            require(sorted([(m['Source'], m['Destination'], m['RW']) for m in candidate['Mounts']])
                    == sorted([(m['Source'], m['Destination'], m['RW']) for m in old['Mounts']]), '候选挂载不符。')
            self.guard()
            self.save('stopping-old')
            self.docker('stop', '--time', '40', old['Id'])
            self.guard()
            self.state['catalog_before'] = self.catalog()
            (self.backup / 'files').mkdir()
            self.state['existed'] = []
            for relative in self.state['managed']:
                path = self.target / relative
                if path.exists():
                    destination = self.backup / 'files' / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, destination)
                    self.state['existed'].append(relative)
            with tarfile.open(self.backup / 'state-before.tar.gz', 'w:gz', compresslevel=1) as archive:
                for relative in ('config', 'data/var', 'data/catalog'):
                    archive.add(self.target / relative, arcname=relative, recursive=True)
            self.state['backup_complete'] = True
            self.save('backup-complete')
            self.state['files_started'] = True
            self.save('installing-files')
            self.install_files()
            self.docker('rename', old['Id'], self.state['old_name'])
            self.docker('rename', self.state['new_id'], NAME)
            self.save('starting-new')
            self.docker('start', self.state['new_id'])
            self.wait_live(self.state['new_id'])
            self.docker('exec', self.state['new_id'], 'python', '/opt/hotfix/selfcheck.py', timeout=240)
            self.state['catalog_after'] = self.catalog()
            self.save('complete')
            atomic(self.target / 'backups/LAST-HOTFIX-20261210', str(self.backup) + '\n')
            self.pending.unlink()
            print('补丁安装完成；请按手册进行网页和 PDF 验收。没有启动/停止任何模型或 LycheeRAG 服务。')
        except BaseException:
            try:
                self.rollback(automatic=True)
                print('本次安装失败，原应用及受管文件已恢复；保留诊断与备份。', file=sys.stderr)
            except BaseException as exc:
                print('自动恢复未完成：' + str(exc) + '\n保留所有容器，按 recover 步骤处理。', file=sys.stderr)
            raise

    def load_backup(self, path):
        self.backup = Path(path).resolve()
        require(self.backup.parent == self.target / 'backups', '备份不属于此部署目录。')
        self.state = json.loads((self.backup / 'state.json').read_text())
        require(self.state['target'] == str(self.target) and self.state['socket'] == self.endpoint, '备份目录或 Docker 不符。')

    def rollback(self, automatic=False):
        if not automatic:
            current = self.inspect(NAME)
            require(current['Id'] == self.state.get('new_id'),
                    '应用容器在补丁后已被重新创建；拒绝用旧备份操作新容器。先核对后续部署/模型切换。')
            self.guard()
            for relative, digest in self.state.get('installed_hashes', {}).items():
                require((self.target / relative).is_file() and sha(self.target / relative) == digest,
                        '安装后文件又被修改，拒绝覆盖：' + relative + '。请先核对后续模型/配置改动。')
        new = self.inspect(self.state.get('new_id', self.state['candidate_name']), optional=True)
        old = self.inspect(self.state['old_id'])
        if new and new['State'].get('Running'):
            self.docker('stop', '--time', '40', new['Id'])
        if new and new['Name'].lstrip('/') == NAME:
            self.docker('rename', new['Id'], self.state['candidate_name'] + '-failed')
        if self.state.get('files_started'):
            require(self.state.get('backup_complete'), '备份未完成，拒绝恢复不完整文件集合。')
            require(not old['State'].get('Running'), '原容器仍运行；拒绝替换其文件。')
            if not automatic:
                self.guard()
            for relative in self.state['managed']:
                path = self.target / relative
                if relative in self.state['existed']:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(self.backup / 'files' / relative, path)
                elif path.exists():
                    path.unlink()
            # Preserve new conversations, files and checkpoints. Restore only built-in catalog pointers.
            path = self.target / 'data/var/backend/demo.db'
            with sqlite3.connect(str(path), timeout=15) as db:
                for identifier, version, draft in self.state.get('catalog_before', []):
                    db.execute('UPDATE office_resource SET published_version=?,draft=? WHERE id=?', (version, draft, identifier))
        if old['Name'].lstrip('/') != NAME:
            self.docker('rename', old['Id'], NAME)
        if not old['State'].get('Running'):
            self.docker('start', old['Id'])
        self.wait_live(old['Id'])
        self.save('rolled-back')
        if self.pending.exists():
            self.pending.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['check', 'apply', 'rollback', 'recover', 'verify'])
    parser.add_argument('target', type=Path)
    parser.add_argument('backup', nargs='?')
    parser.add_argument('--socket', help='unix:///var/run/docker.sock or unix:///run/lycheerag/docker.sock')
    args = parser.parse_args()
    require(os.geteuid() == 0, '请用 sudo python3 执行本工具。')
    os.umask(0o077)
    installer = Installer(Path(__file__).resolve().parent, args.target, args.socket)
    (installer.target / 'backups').mkdir(mode=0o700, exist_ok=True)
    with open(installer.target / 'backups/.hotfix-20261210.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == 'check':
            installer.check()
        elif args.action == 'apply':
            installer.apply()
        elif args.action == 'verify':
            current = installer.inspect(NAME)
            require(current['Config'].get('Labels', {}).get('io.opencode-demo.hotfix') == VERSION, '当前容器未使用本补丁。')
            installer.docker('exec', NAME, 'python', '/opt/hotfix/selfcheck.py', timeout=240)
            print('运行中容器 PDF/Excel、50 MiB、900 秒自检通过；模型和浏览器验收见手册。')
        else:
            backup = args.backup or (installer.pending.read_text().strip() if installer.pending.exists() else '')
            require(backup, '需要本次备份路径。')
            installer.load_backup(backup)
            if args.action == 'recover':
                require(installer.pending.exists() and installer.pending.read_text().strip() == str(installer.backup)
                        and installer.state['phase'] not in ('complete', 'rolled-back'),
                        'recover 仅用于本次未完成操作；已成功安装需使用 rollback 并检查后续改动。')
            installer.rollback(automatic=args.action == 'recover')
            print('已恢复原应用，业务数据库和新产物保留。')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('错误：' + str(exc), file=sys.stderr)
        sys.exit(1)
