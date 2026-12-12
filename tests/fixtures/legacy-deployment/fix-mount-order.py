#!/usr/bin/env python3
"""Repair only the order-sensitive mount comparison in a verified media copy."""
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def repair(media):
    media = Path(media).resolve()
    subprocess.run(['sha256sum', '-c', 'SHA256SUMS', '--quiet'], cwd=str(media), check=True)
    script, sums = media / 'install.py', media / 'SHA256SUMS'
    original, manifest = script.read_text(), sums.read_text()
    updated = original
    for who in ('candidate', 'old'):
        expression = "[(m['Source'], m['Destination'], m['RW']) for m in " + who + "['Mounts']]"
        if updated.count(expression) != 1 or 'sorted(' + expression + ')' in updated:
            raise RuntimeError('脚本已修正或版本不符，未修改')
        updated = updated.replace(expression, 'sorted(' + expression + ')')
    compile(updated, str(script), 'exec')
    lines = manifest.splitlines()
    matches = [i for i, line in enumerate(lines) if line.split()[1:] in (['install.py'], ['./install.py'])]
    if len(matches) != 1:
        raise RuntimeError('install.py 校验条目数量异常：' + str(len(matches)))
    backup = Path(tempfile.mkdtemp(prefix='mount-order-before-', dir=str(media.parent)))
    for path in (script, sums):
        shutil.copy2(path, backup / path.name)
    try:
        script.write_text(updated)
        lines[matches[0]] = hashlib.sha256(script.read_bytes()).hexdigest() + chr(32) * 2 + 'install.py'
        sums.write_text(chr(10).join(lines) + chr(10))
        subprocess.run(['sha256sum', '-c', 'SHA256SUMS', '--quiet'], cwd=str(media), check=True)
    except BaseException:
        script.write_text(original)
        sums.write_text(manifest)
        raise
    print('修正完成；原安装器和清单备份：' + str(backup))
    print('仅忽略挂载列表顺序；所有源路径、目标路径、读写权限和数量仍须一致。未启停任何容器。')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('用法：sudo python3 fix-mount-order.py MEDIA')
    try:
        repair(sys.argv[1])
    except Exception as error:
        sys.exit('停止：' + str(error))
