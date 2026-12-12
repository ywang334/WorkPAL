"""Bounded project indexing, source windows and deterministic project artifacts."""

import difflib
import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from pathlib import PurePosixPath

from packages.adapters.st_code import basic_st_issues, tokens
from packages.adapters.st_workflow import add_comments, code_mask, declaration_tokens, stop_blocks
from packages.contracts.st_code import STProjectUnit, STSourceFile
from packages.domain.core import DomainError

CHUNK_CHARS = 6000
CHUNK_LINES = 160
CHUNK_BYTES = 9000


def source_files(request):
    return request.files or [STSourceFile(path=request.filename, code=request.code)]


def is_project(request):
    return bool(request.files) or len(request.code) > 12000 or len(request.code.splitlines()) > 600


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def project_digest(request):
    return digest(json.dumps([(f.path, f.code) for f in source_files(request)], ensure_ascii=False))


def scan_initializations(file, symbols):
    """Prove entry initialization only for simple, straight-line assignment POUs.

    Control flow, calls, external state and indirect writes deliberately opt out.
    This is a narrow contradiction check, never a general PLC execution claim.
    """
    masked = code_mask(file.code).splitlines()
    facts = []
    for symbol in symbols:
        if symbol['path'] != file.path or symbol['kind'] not in {'PROGRAM', 'FUNCTION_BLOCK'}:
            continue
        start, end = symbol['line_start'], symbol['line_end']
        section = '\n'.join(masked[start-1:end])
        declarations = list(re.finditer(r'\bEND_VAR\b', section, re.I))
        if not declarations or re.search(r'\bVAR_(?:EXTERNAL|GLOBAL|IN_OUT)\b', section, re.I):
            continue
        offset = declarations[-1].end()
        body = section[offset:]
        body = re.sub(r'\bEND_(?:PROGRAM|FUNCTION_BLOCK)\b\s*;?\s*$', '', body, flags=re.I)
        statements = []
        cursor, current_line = 0, start + section.count('\n', 0, offset)
        for match in re.finditer(r'([^;]+);', body):
            statement = re.fullmatch(r'\s*([A-Za-z_]\w*)\s*:=\s*([A-Za-z_\d\s.+*/()-]+)\s*', match[1])
            if not statement or re.search(r'\b[A-Za-z_]\w*\s*\(', statement[2]):
                break
            position = match.start(1)+len(match[1])-len(match[1].lstrip())
            current_line += body.count('\n', cursor, position)
            cursor = position
            statements.append((statement[1], statement[2].strip(), current_line))
        else:
            if not statements or body[body.rfind(';')+1:].strip():
                continue
            seen, candidates, proven = set(), {}, set()
            for name, expression, line in statements:
                key = name.upper()
                reads = {word.upper() for word in re.findall(r'\b[A-Za-z_]\w*\b', expression)}
                if key not in seen and re.fullmatch(r'[+-]?0+(?:\.0+)?', expression):
                    candidates[key] = (name, line)
                if key in candidates and key in reads and key not in proven:
                    original_name, reset_line = candidates[key]
                    facts.append(dict(variable=original_name, line=reset_line, pou_start=start, pou_end=end,
                                      fact='直线赋值代码在本次 POU 执行的累加前先清零，不会仅因未复位而跨扫描累加。'))
                    proven.add(key)
                seen.update(reads | {key})
    return facts


def index_project(files):
    symbols, dependencies, units = [], [], []
    for file in files:
        masked = code_mask(file.code)
        lines = file.code.splitlines(keepends=True)
        declarations = list(re.finditer(r'(?im)^[ \t]*(PROGRAM|FUNCTION_BLOCK|FUNCTION|TYPE)\s+(\w+)', masked))
        for match in declarations:
            start = masked.count('\n', 0, match.start()) + 1
            closing = re.search(r'(?im)^[ \t]*END_' + match[1] + r'\b', masked[match.end():])
            end = masked.count('\n', 0, match.end() + closing.end()) + 1 if closing else len(lines)
            snippet = ''.join(lines[start - 1:end])
            # Interfaces and nearby implementation are bounded separately from source coverage.
            header_end = snippet.upper().rfind('END_VAR')
            interface = snippet[:header_end + 7] if header_end >= 0 else snippet.split('\n')[0]
            if len(symbols) >= 1024:
                continue
            symbols.append(dict(name=match[2], kind=match[1].upper(), path=file.path,
                                line_start=start, line_end=end, interface=interface[:2500],
                                interface_truncated=len(interface) > 2500))
        start, size, byte_size = 1, 0, 0
        for number, line in enumerate(lines, 1):
            if number > start and (size + len(line) > CHUNK_CHARS or byte_size + len(line.encode()) > CHUNK_BYTES or number - start >= CHUNK_LINES):
                units.append(STProjectUnit(id=f'U{len(units)+1:04}', path=file.path, line_start=start, line_end=number-1))
                start, size, byte_size = number, 0, 0
            size += len(line)
            byte_size += len(line.encode())
            # Avoid joining the next POU into the same window.
            if (size >= 2500 or number == len(lines)) and re.match(r'^\s*END_(PROGRAM|FUNCTION_BLOCK|FUNCTION|TYPE)\b', code_mask(line), re.I):
                units.append(STProjectUnit(id=f'U{len(units)+1:04}', path=file.path, line_start=start, line_end=number))
                start, size, byte_size = number + 1, 0, 0
        if start <= len(lines):
            units.append(STProjectUnit(id=f'U{len(units)+1:04}', path=file.path, line_start=start, line_end=len(lines)))
    for file in files:
        words = {word.upper() for word in re.findall(r'\b\w+\b', code_mask(file.code))}
        for symbol in symbols:
            if symbol['path'] != file.path and symbol['name'].upper() in words:
                dependencies.append(dict(source=file.path, target=symbol['path'], symbol=symbol['name']))
    return symbols, dependencies, units


def unit_payload(file, unit, files, symbols, dependencies, initializations=None):
    lines = file.code.splitlines()
    related = {d['target'] for d in dependencies if d['source'] == file.path}
    related.update(d['source'] for d in dependencies if d['target'] == file.path)
    context, size = [], 0
    for symbol in sorted(symbols, key=lambda s: s['path'] != file.path):
        if symbol['path'] != file.path and symbol['path'] not in related:
            continue
        snippet = dict(symbol)
        other = next(f for f in files if f.path == symbol['path'])
        body = '\n'.join(other.code.splitlines()[symbol['line_start']-1:symbol['line_end']])
        if symbol['path'] != file.path and len(body) <= 2500:
            snippet['implementation'] = body
        length = len(json.dumps(snippet, ensure_ascii=False))
        if size + length > 12000:
            context.append({'notice': '关联声明/实现超出本轮上下文预算；未展示部分不能据此确认缺陷。'})
            break
        context.append(snippet)
        size += length
    # A middle window must see the enclosing POU's entry, especially per-scan
    # resets. Adjacent lines and declarations alone hide this execution context.
    enclosing = [s for s in symbols if s['path'] == file.path
                 and s['line_start'] <= unit.line_end and s['line_end'] >= unit.line_start]
    entry_lines = set()
    for symbol in enclosing:
        start = symbol['line_start']
        body = '\n'.join(lines[start-1:symbol['line_end']])
        declarations = list(re.finditer(r'\bEND_VAR\b', code_mask(body), re.I))
        if declarations:
            start += body[:declarations[-1].end()].count('\n') + 1
        entry_lines.update(range(start, min(start+16, symbol['line_end']+1)))
    return dict(chunk_id=unit.id, source_sha256=digest(file.code), path=file.path,
                line_start=unit.line_start, line_end=unit.line_end,
                source_lines=[dict(line=i, text=lines[i-1]) for i in range(unit.line_start, unit.line_end+1)],
                pou_entry_lines=[dict(line=i, text=lines[i-1]) for i in sorted(entry_lines)
                                 if not unit.line_start <= i <= unit.line_end],
                verified_initializations=[f for f in (scan_initializations(file, symbols) if initializations is None else initializations)
                                          if f['pou_start'] <= unit.line_end and f['pou_end'] >= unit.line_start],
                context_rule='pou_entry_lines 是同一 POU 的入口原文，可能含每扫描复位；中间窗口不是独立循环。上下文是摘录，不足以证明不存在其他赋值、复位或保护。',
                neighboring_lines=[dict(line=i, text=lines[i-1]) for i in range(max(1, unit.line_start-6), min(len(lines), unit.line_end+6)+1)
                                   if not unit.line_start <= i <= unit.line_end],
                related_symbols=context,
                dependencies=[d for d in dependencies if d['source'] == file.path or d['target'] == file.path])


def apply_project_edits(source, edits, bugs):
    """Apply original-line patches atomically; preserve declarations and stop policy."""
    lines = source.splitlines(keepends=True)
    allowed = {b.id for b in bugs if b.confidence == 'confirmed'}
    last = 0
    for edit in sorted(edits, key=lambda e: e.line_start):
        if (not 1 <= edit.line_start <= edit.line_end <= len(lines) or edit.line_start <= last
                or not set(edit.bug_ids) <= allowed):
            raise ValueError('补丁越界、重叠或关联了未确认问题')
        if len(edit.replacement) > 3000:
            raise ValueError('单个补丁超过 3000 字符，请缩小修改范围')
        # When evidence is strictly in an IF's THEN body, its other branches
        # are outside the authorized fix. In particular, a divide-by-zero fix
        # must not silently choose a new disabled-output policy.
        original = ''.join(lines[edit.line_start-1:edit.line_end])
        def alternatives(code):
            block = code_mask(code).splitlines()
            if not block or not re.fullmatch(r'\s*IF\b.+\bTHEN\s*', block[0], re.I):
                return None
            if not re.fullmatch(r'\s*END_IF\s*;\s*', block[-1], re.I):
                return None
            depth = 0
            for index, line in enumerate(block):
                for word in re.findall(r'\b(?:IF|END_IF|ELSE|ELSIF)\b', line, re.I):
                    word = word.upper()
                    if word == 'IF':
                        depth += 1
                    elif word == 'END_IF':
                        depth -= 1
                    elif depth == 1:
                        return index
            return len(block)-1
        branch = alternatives(original)
        evidence = [b for b in bugs if b.id in edit.bug_ids]
        if branch is not None and evidence and all(
            edit.line_start < b.line_start <= b.line_end < edit.line_start+branch for b in evidence
        ):
            replacement_branch = alternatives(edit.replacement)
            before_lines, after_lines = original.splitlines(), edit.replacement.splitlines()
            if (replacement_branch is None or tokens(before_lines[0]) != tokens(after_lines[0])
                    or tokens('\n'.join(before_lines[branch:])) != tokens('\n'.join(after_lines[replacement_branch:]))):
                raise ValueError('补丁改变了问题证据以外的 IF 条件或 ELSE 分支；仅修复 THEN 内部错误，不得擅自改变禁用/其他分支的保持与复位策略')
        last = edit.line_end
    for edit in sorted(edits, key=lambda e: e.line_start, reverse=True):
        replacement = edit.replacement
        if replacement and not replacement.endswith('\n'):
            replacement += '\n'
        lines[edit.line_start-1:edit.line_end] = [replacement] if replacement else []
    fixed = ''.join(lines)
    if declaration_tokens(fixed) != declaration_tokens(source):
        raise ValueError('补丁改变了 POU 接口或变量声明')
    before = {(b['name'], tuple(b['tokens'])) for b in stop_blocks(source)}
    after = {(b['name'], tuple(b['tokens'])) for b in stop_blocks(fixed)}
    if before != after:
        raise ValueError('补丁改变了停止分支策略，需工程人员单独确认')
    # A local patch cannot hide a failing input or silently remove an output write.
    def assignments(code):
        return {m.upper() for m in re.findall(r"(?m)([A-Za-z_]\w*(?:\s*\[[^]\n]+\])?(?:\.\w+)*)\s*:=", code_mask(code))}
    if not assignments(source) <= assignments(fixed):
        raise ValueError('补丁删除了原有赋值目标：' + ', '.join(sorted(assignments(source)-assignments(fixed))) + '；必须保留对这些变量的赋值，不得通过不写输出规避缺陷')
    def calls_with_scopes(code):
        scopes, calls = [], []
        for line in code_mask(code).splitlines():
            line = line.strip()
            if re.match(r'END_(IF|CASE|FOR|WHILE|REPEAT)\b', line, re.I) and scopes:
                scopes.pop()
            if re.match(r'(?:ELSE|ELSIF)\b', line, re.I) and scopes:
                scopes[-1] = line.upper()
            match = re.match(r'(\w+)\s*\(', line)
            if match and match[1].upper() not in {'IF','ELSIF','WHILE','FOR','CASE'}:
                calls.append((match[1].upper(), tuple(scopes)))
            if re.match(r'(?:IF\b.*\bTHEN|CASE\b.*\bOF|FOR\b.*\bDO|WHILE\b.*\bDO|REPEAT\b)', line, re.I):
                scopes.append(line.upper())
        return calls
    if calls_with_scopes(source) != calls_with_scopes(fixed):
        raise ValueError('补丁改变了功能块调用顺序或执行条件；不能通过跳过扫描调用隐藏被调POU的缺陷')
    def numeric_arguments(code):
        return [(m[1].upper(), m[2]) for m in re.finditer(
            r"(?:\(|,)\s*([A-Za-z_]\w*)\s*:=\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?=[,)])", code_mask(code))]
    if numeric_arguments(source) != numeric_arguments(fixed):
        raise ValueError('补丁改变了调用的数值输入，不能通过替换触发条件隐藏被调 POU 的缺陷')
    def numeric_constants(code):
        return Counter(t.upper() for t in tokens(code) if re.fullmatch(r'[+-]?\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?', t))
    if numeric_constants(source) - numeric_constants(fixed):
        raise ValueError('补丁移除或改变了原算法的数值常量；未经等价性证明的算法改写应保留建议，不发布补丁')
    introduced = set(numeric_constants(fixed)) - set(numeric_constants(source))
    if any(float(value.replace('_', '')) != 0 for value in introduced):
        raise ValueError('补丁引入原文没有的非零数值常量或阈值；不得擅自引入 epsilon、量程或周期约定，只能保留建议')
    old_issues = set(basic_st_issues(source))
    if set(basic_st_issues(fixed)) - old_issues:
        raise ValueError('补丁引入新的 ST 基础结构问题')
    if edits and tokens(source) == tokens(fixed):
        raise ValueError('补丁未改变有效代码，不能声明已修复')
    return fixed


def file_outputs(file, comments, edits, bugs):
    annotated = add_comments(file.code, comments) if comments is not None else None
    fixed = apply_project_edits(file.code, edits, bugs) if edits else file.code
    changes = ''.join(difflib.unified_diff(file.code.splitlines(keepends=True), fixed.splitlines(keepends=True),
                                         fromfile='original/' + file.path, tofile='proposed/' + file.path))
    return annotated, fixed, changes


def project_exports(run):
    project = run.project
    original = {f.path: f.code for f in source_files(run.request)}
    def zipped(values):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, code in values.items():
                archive.writestr(name, code)
        return stream.getvalue()
    output = {'original-project.zip': zipped(original)}
    if project is None:
        return output
    report = ['# ST 项目审阅与优化', project.summary,
              '未调用 PLC 编译器，测试草稿与工程测试计划未在目标 PLC 执行。',
              f'完整分析单元：{project.completed_units}/{project.total_units}；状态：{run.status}',
              '## 范围与未完成项', *project.warnings]
    bundle = {f'original/{p}': text for p, text in original.items()}
    diff = ''
    for file in project.files:
        report += [f'## {file.path}', f'已分析 {file.reviewed_lines}/{file.total_lines} 行', *file.errors]
        if 'comment' in run.request.actions:
            bundle['annotated/' + file.path] = file.annotated_code if file.annotated_code is not None else original[file.path]
        if 'fix' in run.request.actions:
            bundle['proposed/' + file.path] = file.fixed_code if file.fixed_code is not None else original[file.path]
        diff += file.changes
        for bug in file.bugs:
            report += [f'### {bug.id} {bug.title}', f'{bug.path}:{bug.line_start}-{bug.line_end} · {bug.confidence} · {bug.disposition}',
                       '```st\n'+bug.evidence+'\n```', bug.explanation, bug.suggestion, bug.fix_explanation]
    for finding in project.integration_findings:
        report += [f'## 跨文件：{finding.title}', f'{finding.path}:{finding.line_start}-{finding.line_end}',
                   finding.explanation, finding.suggestion]
    for i, test in enumerate(project.tests, 1):
        report += [f'## 项目测试 {i}：{test.title}', ', '.join(test.paths), test.preconditions,
                   *[f'{n}. {s}' for n,s in enumerate(test.steps, 1)], '预期：'+test.expected,
                   '关联问题：'+', '.join(test.related_bug_ids)]
    for test in project.unit_tests:
        if test.get('test_code'):
            bundle['tests/' + test['id'] + '.st'] = test['test_code']
        report += [f"## 单元测试：{test['path']} / {test['name']}", test.get('note', ''),
                   *[case['title'] + '：' + case['expected'] for case in test.get('tests', [])]]
    output['report.md'] = '\n\n'.join(report) + '\n'
    output['changes.diff'] = diff
    output['project-result.json'] = json.dumps(dict(project=project.model_dump(), source_sha256=run.source_sha256,
                                                   model_id=run.model_id, workflow_version=run.workflow_version), ensure_ascii=False, indent=2)
    bundle.update({k:v for k,v in output.items() if isinstance(v,str)})
    output['project-results.zip'] = zipped(bundle)
    return output


def decode_source(raw, path):
    encodings = ['utf-8-sig', 'gb18030']
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        encodings = ['utf-16']
    for encoding in encodings:
        try:
            return STSourceFile(path=path, code=raw.decode(encoding))
        except UnicodeError:
            continue
    raise DomainError('ST_IMPORT_INVALID', f'{PurePosixPath(path).name} 不是可识别的文本编码', 422)


def bounded_payload(payload, byte_limit):
    """Conservative UTF-8 byte ceiling, below the configured 32K model context.

    Code and engineering requirements are never silently shortened. Optional
    dependency excerpts and duplicate evidence are reduced with an explicit notice.
    """
    payload = json.loads(json.dumps(payload, ensure_ascii=False))
    for field in ('bugs', 'file_findings'):
        for bug in payload.get(field, []):
            bug.pop('evidence', None)  # Original code lines and locations remain authoritative.
    for unit in payload.get('coverage', []):
        unit.pop('error', None)
    def size():
        return len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode())
    omitted = []
    for field in ('related_symbols', 'neighboring_lines', 'coverage', 'accepted_changes', 'pou_entry_lines', 'verified_initializations', 'dependencies'):
        while size() > byte_limit and payload.get(field):
            payload[field].pop()
            if field not in omitted:
                omitted.append(field)
            payload['context_notice'] = '受上下文预算限制，以下辅助内容未完整展示：' + '、'.join(omitted) + '。不得将未展示内容当作不存在。'
    if size() > byte_limit:
        raise DomainError('ST_CONTEXT_BUDGET', '源码窗口与工程说明超过模型上下文预算，请精简工程说明或拆开超长单行。', 422)
    return payload
