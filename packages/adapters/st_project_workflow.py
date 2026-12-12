"""Sequential bounded project stages with validated, input-bound checkpoints."""

import asyncio
import json
import os
import re
import uuid

from packages.adapters.st_code import tokens, validate_result
from packages.adapters.st_project import (
    apply_project_edits,
    bounded_payload,
    digest,
    file_outputs,
    index_project,
    scan_initializations,
    source_files,
    unit_payload,
)
from packages.adapters.st_workflow import COMMON, add_comments, repair_control_region
from packages.contracts.st_code import (
    STProjectChunkResult,
    STProjectFileResult,
    STProjectFinding,
    STProjectIntegration,
    STProjectRepair,
    STProjectResult,
    STResult,
    STStart,
)
from packages.domain.core import DomainError

ANALYZE = (
    '这是项目中一个源码窗口；只报告 source_lines 范围内的真实行号，不能把窗口边界当成缺失代码。'
    'related_symbols 提供其他 POU 的声明和有界实现，dependencies 是文本索引而非编译结论。'
    '核对调用接口、输入范围、单位、返回值、共享状态、扫描顺序、定时器复位和循环成本。'
    '已确认问题必须能从展示的代码证明；外部库/任务周期/设备语义未知时仅 possible。'
    '不要把未展示的实现当作不存在。TON 每扫描 IN=FALSE 会复位，不需要虚构 RESET。'
    '必须先检查 pou_entry_lines：入口已经复位的累加器不会因中间窗口没有复位而跨扫描无限增长。'
    'verified_initializations 是平台根据完整直线赋值POU核实的清零事实，不能声称这些变量缺少每扫描初始化。'
    'category 区分 correctness(可证明的逻辑错误)、performance、maintainability、numerical、engineering。'
    '无周期/误差/功能约定时，性能、精度、维护性、禁用后的保持或复位策略只能 possible。'
    'repair_scope=local 仅用于本窗口可独立修复的错误；被调用POU内的错误用dependency，不在调用端换输入或跳过调用；需工程约定或整段重构用manual。'
    '不凭名称假设停止策略；优化建议需保持接口及行为，无法证明等价就只给建议。'
    '按 actions 返回：未选 review/fix 时 findings=[]，未选 comment 时 comments=[]。'
    '最多5个问题，每项解释和建议最多120字；只引用当前窗口内能证明问题的最少行，不扩展到未提供的整份文件。注释最多12条、每条60字，'
    '只解释实际行为，text不含换行或块注释符。没有问题可以 findings=[]。'
    'chunk_id、source_sha256 必须与输入逐字一致。'
)
REPAIR = (
    '仅为 bugs 中 confirmed 且 not_fixed 的问题给最小行补丁，原始绝对行号不得越出 line_start/line_end。'
    'replacement_lines 是完整替换代码的字符串数组，每个元素一行。必须写出该块完整的赋值、ELSE和END_IF等结束语句，不能只返回IF开头。合计最多3000字符，不能重写文件、修改声明/接口或停止分支。'
    '补丁范围不得重叠，一个补丁可关联多个问题。不得删除原有赋值目标、修改调用的数值输入来隐藏缺陷；若问题在被调POU中，本文件不改调用参数，应保留原文。跨窗口修改或工程条件不足时edits=[]。'
    '必须保留原有功能块调用顺序和执行条件，不得通过跳过扫描调用隐藏被调POU的缺陷。依赖POU内部的问题应修复依赖文件，本文件edits=[]。必须实际改变有效代码才能关联bug_ids，不用注释冒充修复。解释最多100字。'
    '不得引入原文没有的非零数值常量。除零保护用与零的精确比较，禁止擅自添加epsilon或接近零的阈值，必须保持所有原本合法非零输入的行为。'
    '只修复 bugs 中 confirmed 且 repair_scope=local 的问题，possible/工程约定不是改动许可。若证据只在 IF 的 THEN 内，不得改变外层 IF 条件或新增/修改其 ELSE 分支；应在原 THEN 内做最小防护，保留禁用时的原行为。'
    'chunk_id、source_sha256 必须与输入逐字一致。'
)
INTEGRATE = (
    '复核当前文件与依赖文件的项目关系，不重新编写源码。仅使用展示的上下文；没有展示的内容不能当成缺失。'
    'findings只写跨文件的新问题，必须带真实 path、line_start/line_end，平台从原始文件提取证据，最多4项。'
    '每个问题仅引用最多10行关键证据，严禁将整个大文件或整个窗口作为证据范围。没有跨文件依赖时 findings=[]。'
    '逐块分析已覆盖整份文件；不要根据第一个窗口推断后续实现缺失，也不要重复单文件性能或精度建议。'
    '不要重复file_findings中的已知问题。没有充分证据的工程假设仅possible。'
    '未选review/fix时findings=[]。未选test时tests=[]。summary最多300字。'
    '选test时给3至6个可落地的工程测试计划，包含正常、边界、跨POU调用/扫描顺序、异常与回归。'
    '测试 paths 必须是工程现有文件，提供确定输入、操作步骤及预期；未知周期/硬件条件写入前提而不是编造。'
    'tests是目标工程manual测试设计，不是已执行结果；related_bug_ids只能引用输入现有问题。'
    'accepted_changes列出已校验建议补丁及问题处置，测试必须区分原始版与建议版的预期；不要要求用户通过修改生产逻辑来让测试通过。'
    '每项说明最多150字。不能声称编译通过、PLC执行通过或验证安全。'
)


def classify_finding(bug, instructions=''):
    """Keep optimization and unspecified engineering policies out of auto-repair."""
    disabled = r'禁用|未使能|未启用|disabled|enable\s*(?:=|:=|为|is)?\s*false'
    policy = r'复位|清零|保持|残留|有效|reset|retain|valid'
    claim = bug.title + ' ' + bug.explanation
    explicit_policy = (re.search(disabled, instructions, re.I)
                       and re.search(policy, instructions, re.I)
                       and re.search(r'必须|应|要求|约定|must|shall|should|=|:=', instructions, re.I))
    if re.search(disabled, claim, re.I) and re.search(policy, claim, re.I) and not explicit_policy:
        bug.category = 'engineering'
    if bug.category != 'correctness' or re.search(
        r'精度|浮点累加|性能|效率|冗余|优化|重复代码|扫描周期过长|维护困难|代码冗长', bug.title
    ):
        bug.confidence, bug.disposition, bug.repair_scope = 'possible', 'needs_context', 'manual'
        bug.fix_explanation = '需明确数值误差、周期预算或工程约定；保留建议，不自动改写算法。'
    elif bug.repair_scope != 'local':
        bug.fix_explanation = ('问题涉及依赖 POU，保留调用条件；请结合依赖文件的审阅和补丁复核。'
                               if bug.repair_scope == 'dependency' else '需要工程约定或较大范围改动，保留建议供人工复核。')
    return bug


async def run_project(engine, run):
    files = source_files(run.request)
    symbols, dependencies, units = index_project(files)
    initializations = {f.path: scan_initializations(f, symbols) for f in files}
    run.project = project = STProjectResult(symbols=symbols, dependencies=dependencies, units=units,
                                           total_units=len(units))
    if run.retry_of:
        previous = engine.get(run.retry_of)
        if previous.model_id == run.model_id and previous.source_sha256 == run.source_sha256:
            run.project_checkpoints = previous.project_checkpoints.copy()
    limit = max(30, min(900, int(os.getenv('ST_PROJECT_STAGE_TIMEOUT_SECONDS', '240'))))
    selected = set(run.request.actions)
    for file in files:
        project.files.append(STProjectFileResult(path=file.path, source_sha256=digest(file.code),
                                                total_lines=len(file.code.splitlines())))
    names = [s['name'].upper() for s in symbols]
    if len(symbols) >= 1024:
        project.warnings.append('POU/类型索引达到1024项上限；其余源码仍逐块分析，额外符号需按子项目复核。')
    if len(names) != len(set(names)):
        project.warnings.append('检测到同名 POU/类型；可能属于不同命名空间，索引无法替代厂商工程解析，相关结论需确认。')
    if any(s['interface_truncated'] for s in symbols):
        project.warnings.append('部分大型声明超过依赖上下文预算；源码仍逐块分析，跨文件结论仅覆盖每轮展示的声明。')

    def persist(stage=None):
        if engine.get(run.run_id).status != 'running':
            raise asyncio.CancelledError()
        if stage:
            run.stage = stage
        project.summary = f'正在处理项目：{project.completed_units}/{project.total_units} 个源码单元完成。'
        engine.save(run)

    async def call(key, stage, schema, payload, instruction, validate):
        payload = dict(**payload, actions=run.request.actions, dialect=run.request.dialect,
                       instructions=run.request.instructions)
        payload = bounded_payload(payload, 24000-len((COMMON+instruction).encode()))
        if payload.get('context_notice'):
            project.warnings.append(key + '：' + payload['context_notice'])
        fingerprint = digest(json.dumps(dict(payload=payload, instruction=instruction,
                                             schema=schema.model_json_schema(), workflow='st-project-v2.1'),
                                        ensure_ascii=False, sort_keys=True))
        cached = run.project_checkpoints.get(key)
        if cached and cached.get('fingerprint') == fingerprint:
            try:
                value = schema.model_validate(cached['output'])
                result = validate(value)
                if key not in run.reused_stages:
                    run.reused_stages.append(key)
                persist(stage)
                return result
            except (ValueError, DomainError):
                pass
        feedback = ''
        previous_output = None
        for attempt in range(2):
            request_id = 'st-project-' + uuid.uuid4().hex
            run.stage_requests.setdefault(key, []).append(request_id)
            run.attempt_count += 1
            persist(stage)
            value = None
            try:
                value = await asyncio.wait_for(engine.client.st_generate(
                    schema, dict(**payload, correction=feedback, **({'previous_output':previous_output} if previous_output and len(json.dumps(previous_output, ensure_ascii=False).encode()) + len(json.dumps(payload, ensure_ascii=False).encode()) < 19000 else {})), COMMON + instruction, request_id), limit)
                value = schema.model_validate(value)
                result = validate(value)
                run.project_checkpoints[key] = dict(fingerprint=fingerprint, output=value.model_dump())
                persist(stage)
                return result
            except TimeoutError:
                raise DomainError('ST_RESULT_UNKNOWN', f'{key} 超过 {limit} 秒，未自动重发；其他单元继续处理。', 503) from None
            except (ValueError, DomainError) as exc:
                if isinstance(exc, DomainError) and exc.code not in {'ST_OUTPUT_INVALID', 'AGENT_OUTPUT_INVALID', 'ST_PATCH_REJECTED'}:
                    raise
                if value is not None and hasattr(value, 'model_dump'):
                    previous_output = value.model_dump()
                    run.stage_results[key + '/rejected'] = previous_output
                feedback = (exc.message if isinstance(exc, DomainError) else str(exc))[:1200]
                run.validation_feedback.append(f'{key} 第{attempt+1}次：{feedback}')
                persist(stage)
                if attempt:
                    if isinstance(exc, DomainError) and exc.code == 'ST_PATCH_REJECTED':
                        raise
                    raise DomainError('ST_STAGE_INVALID', f'{key} 两次结果未通过校验：{feedback}', 503) from exc

    persist('index')
    unavailable, stopped = 0, False
    for file, output in zip(files, project.files):
        if stopped:
            break
        comments, edits = [], []
        project.current_path = file.path
        file_units = [u for u in units if u.path == file.path]
        for unit in file_units:
            unit.status = 'running'
            payload = unit_payload(file, unit, files, symbols, dependencies, initializations[file.path])
            def receipt(value):
                if value.chunk_id != unit.id or value.source_sha256 != digest(file.code):
                    raise ValueError('源码摘要或窗口编号不匹配')
            def analyzed(value):
                receipt(value)
                if not selected.intersection({'review', 'fix'}) and value.findings:
                    raise ValueError('未选择问题检查，不能返回问题')
                if 'comment' not in selected and value.comments:
                    raise ValueError('未选择注释')
                for finding in value.findings:
                    if not unit.line_start <= finding.line_start <= finding.line_end <= unit.line_end:
                        raise ValueError('问题证据越出当前窗口，必须使用source_lines中的绝对行号')
                    claim = finding.title + finding.explanation
                    missing_reset = re.search(r'(?:未|没有|缺少|缺失|无).{0,12}(?:复位|重置|清零|初始化)|跨扫描.{0,15}(?:增长|累加|发散)|(?:no|missing|without)\s+(?:reset|initialization)', claim, re.I)
                    if finding.confidence == 'confirmed' and missing_reset:
                        evidence = '\n'.join(file.code.splitlines()[finding.line_start-1:finding.line_end])
                        for fact in payload['verified_initializations']:
                            if re.search(r'\b'+re.escape(fact['variable'])+r'\b', evidence+' '+claim, re.I):
                                raise ValueError(f"结论与原文矛盾：{fact['variable']} 已在第{fact['line']}行、同一POU本次累加前清零。删除缺少复位/跨扫描无限累加的误报，检查verified_initializations。")
                if any(not unit.line_start <= c.line <= unit.line_end for c in value.comments):
                    raise ValueError('注释行号越出窗口')
                if value.comments:
                    add_comments(file.code, value.comments)
                return value
            try:
                # Test-only tasks still read every source window to establish assumptions.
                value = await call(unit.id + '/analysis', 'review', STProjectChunkResult, payload, ANALYZE, analyzed)
                unit_bugs = []
                for number, finding in enumerate(value.findings, 1):
                    bug = STProjectFinding(**finding.model_dump(), path=file.path,
                        id=f'B{int(unit.id[1:])*10+number:05}',
                        evidence='\n'.join(file.code.splitlines()[finding.line_start-1:finding.line_end]),
                        disposition='not_fixed' if finding.confidence == 'confirmed' else 'needs_context',
                        fix_explanation='尚未给出补丁' if finding.confidence == 'confirmed' else '需工程上下文确认')
                    unit_bugs.append(classify_finding(bug, run.request.instructions))
                output.bugs.extend(unit_bugs)
                comments.extend(value.comments)
                output.reviewed_lines += unit.line_end-unit.line_start+1
                project.warnings.extend(f'{file.path} / {unit.id}：{a}' for a in value.assumptions)
                # Coverage measures analysis, independently of optional repairs.
                unit.status = 'completed'
                project.completed_units += 1
                if 'fix' in selected and any(b.confidence == 'confirmed' for b in unit_bugs):
                    unit.repair_status = 'manual'
                    pending = [b.model_dump() for b in unit_bugs if b.confidence == 'confirmed' and b.repair_scope == 'local']
                    region = repair_control_region(file.code, pending) if pending else None
                    plan = None
                    if region and unit.line_start <= region[0] <= region[1] <= unit.line_end:
                        block = file.code.splitlines()[region[0]-1:region[1]]
                        if len(block) <= 48 and len('\n'.join(block)) <= 2500:
                            plan = dict(line_start=region[0], line_end=region[1],
                                        allowed_bug_ids=[b['id'] for b in pending],
                                        source_lines=[dict(line=i, text=file.code.splitlines()[i-1]) for i in range(region[0],region[1]+1)])
                    def repaired(value):
                        receipt(value)
                        if plan and value.edits and (len(value.edits) != 1 or
                            (value.edits[0].line_start,value.edits[0].line_end) != (plan['line_start'],plan['line_end'])):
                            raise ValueError('必须将同一控制块中的修改合并为一个补丁，范围等于 single_edit_repair')
                        if any(not unit.line_start <= e.line_start <= e.line_end <= unit.line_end for e in value.edits):
                            raise ValueError('补丁超出当前窗口')
                        # Each edit must itself change code; declarations/blocks checked after composition.
                        for edit in value.edits:
                            before = '\n'.join(file.code.splitlines()[edit.line_start-1:edit.line_end])
                            if tokens(before) == tokens(edit.replacement):
                                raise ValueError('补丁没有有效代码变化')
                        try:
                            apply_project_edits(file.code, edits + value.edits, output.bugs)
                        except ValueError as exc:
                            raise DomainError('ST_PATCH_REJECTED', str(exc), 422) from exc
                        if any(not set(e.bug_ids) <= {b.id for b in unit_bugs} for e in value.edits):
                            raise ValueError('补丁关联了其他窗口的问题')
                        return value
                    repair = STProjectRepair(chunk_id=unit.id, source_sha256=digest(file.code), edits=[])
                    # Never ask a small model to rewrite a whole long window to
                    # repair an unbounded or cross-window claim.
                    small_local = pending and all(b['line_end']-b['line_start'] < 16 for b in pending)
                    if pending and (plan or small_local and region is None):
                        unit.repair_status = 'pending'
                        try:
                            repair = await call(unit.id + '/repair', 'repair', STProjectRepair,
                                                dict(**payload, bugs=pending, **({'single_edit_repair':plan} if plan else {})),
                                                REPAIR + ('本轮问题在同一控制块：edits只返回一个合并补丁，起止行严格等于single_edit_repair；replacement_lines整合全部确认问题，不重复原控制块。若无法在该块修复则edits=[]。' if plan else ''), repaired)
                            unit.repair_status = 'completed' if repair.edits else 'manual'
                        except DomainError as exc:
                            if exc.code != 'ST_PATCH_REJECTED':
                                unit.repair_status = 'failed'
                                raise
                            unit.repair_status, unit.repair_note = 'withheld', exc.message[:1000]
                            project.warnings.append(f'{file.path} / {unit.id}：补丁未发布，原代码保留；{unit.repair_note}')
                    else:
                        unit.repair_note = '问题涉及依赖、工程约定或超出有界局部补丁范围；保留审阅结论，需人工复核。'
                    edits.extend(repair.edits)
                    for bug in unit_bugs:
                        applicable = [e for e in repair.edits if bug.id in e.bug_ids]
                        if applicable:
                            bug.disposition, bug.fix_explanation = 'fixed', '；'.join(e.explanation for e in applicable)
                        elif bug.confidence == 'confirmed':
                            bug.fix_explanation = ('本轮没有通过校验的局部补丁，保留原逻辑；需工程复核。'
                                                   + (unit.repair_note or bug.fix_explanation))[:500]
                unavailable = 0
            except (ValueError, DomainError) as exc:
                if unit.status != 'completed':
                    unit.status = 'failed'
                unit.error = str(exc)[:1600]
                output.errors.append(f'{unit.id} 第{unit.line_start}–{unit.line_end}行：{unit.error}')
                unavailable = unavailable + 1 if isinstance(exc, DomainError) and exc.code in {'ST_RESULT_UNKNOWN','ST_MODEL_PROTOCOL_ERROR','ST_MODEL_NOT_CONFIGURED','DEPENDENCY_NOT_READY','ST_CONTEXT_BUDGET'} else 0
                if unavailable >= 3:
                    stopped = True
                    project.warnings.append('模型连续3个单元不可用，停止发送后续请求；已保存有效结果，可在服务恢复后重试。')
            # Persist valid partial output after every window, including failures.
            try:
                output.annotated_code, fixed, output.changes = file_outputs(file, comments if 'comment' in selected else None, edits, output.bugs)
                output.fixed_code = fixed if 'fix' in selected else None
            except (ValueError, DomainError) as exc:
                output.errors.append('文件合并校验失败：' + str(exc)[:1000])
                output.annotated_code, output.fixed_code, output.changes = None, None, ''
                for bug in output.bugs:
                    if bug.disposition == 'fixed':
                        bug.disposition, bug.fix_explanation = 'not_fixed', '文件合并校验失败，未发布补丁'
            persist()
            if stopped:
                break

    # Bounded per-file integration avoids a second oversized whole-project prompt.
    integration_failed = stopped
    if selected.intersection({'review', 'fix', 'test'}) and not stopped:
        for file, output in zip(files, project.files):
            project.current_path = file.path
            first = next(u for u in units if u.path == file.path)
            context = unit_payload(file, first, files, symbols, dependencies, initializations[file.path])
            context['allowed_paths'] = [f.path for f in files]
            context['file_findings'] = [b.model_dump() for b in output.bugs[:24]]
            context['accepted_changes'] = [dict(path=f.path, changes=f.changes[:4000])
                                           for f in project.files if f.changes and
                                           (f.path == file.path or any(d['target'] == f.path for d in context['dependencies']))]
            context['coverage'] = [u.model_dump() for u in units if u.path == file.path]
            if len(output.bugs) > 24:
                project.warnings.append(file.path + '：项目复核只展示前24项问题，其余见逐块报告。')
            def integrated(value):
                paths = {f.path: f for f in files}
                ids = {b.id for f in project.files for b in f.bugs}
                if not selected.intersection({'review', 'fix'}) and value.findings:
                    raise ValueError('未选择项目审查')
                if not context['dependencies'] and value.findings:
                    raise ValueError('没有跨文件依赖，只生成工程测试计划，findings必须为空')
                if ('test' in selected) != bool(value.tests):
                    raise ValueError('项目测试计划与所选操作不一致')
                for finding in value.findings:
                    if finding.path not in paths:
                        raise ValueError('跨文件问题引用了不存在的文件')
                    lines = paths[finding.path].code.splitlines()
                    if not 1 <= finding.line_start <= finding.line_end <= len(lines):
                        raise ValueError('跨文件证据行号无效')
                    if finding.line_end - finding.line_start >= 30:
                        raise ValueError('跨文件问题证据过长，请定位到最多30行')
                for test in value.tests:
                    if not set(test.paths) <= paths.keys() or not set(test.related_bug_ids) <= ids:
                        raise ValueError('测试引用了不存在的文件或问题')
                return value
            try:
                value = await call('integration/' + file.path, 'integration', STProjectIntegration,
                                   context, INTEGRATE, integrated)
                for finding in value.findings:
                    original = next(f.code for f in files if f.path == finding.path)
                    confidence = finding.confidence
                    project.integration_findings.append(classify_finding(STProjectFinding(
                        **finding.model_dump(exclude={'confidence'}), confidence=confidence,
                        id=f'B{90000+len(project.integration_findings):05}',
                        evidence='\n'.join(original.splitlines()[finding.line_start-1:finding.line_end]),
                        disposition='not_fixed' if confidence == 'confirmed' else 'needs_context',
                        fix_explanation='跨文件结论保留为工程复核建议，未自动修改关联文件。'), run.request.instructions))
                project.tests.extend(value.tests)
                project.warnings.extend(value.assumptions)
            except (ValueError, DomainError) as exc:
                integration_failed = True
                project.warnings.append(file.path + ' 项目复核未完成：' + str(exc)[:1200])
            persist('integration')
        project.integration_status = 'failed' if integration_failed else 'completed'
    else:
        project.integration_status = 'failed' if stopped else 'not_requested'

    # Reuse the existing validated scan-test pipeline for complete, bounded POUs.
    if 'test' in selected and not stopped:
        from packages.adapters.st_scenarios import variables
        automatic_tests = 0
        for number, symbol in enumerate(symbols, 1):
            if symbol['kind'] not in {'PROGRAM', 'FUNCTION_BLOCK', 'FUNCTION'}:
                continue
            file = next(f for f in files if f.path == symbol['path'])
            project.current_path = file.path
            file_result = next(f for f in project.files if f.path == file.path)
            tested_source = file_result.fixed_code or file.code
            test_symbols, _, _ = index_project([file.model_copy(update={'code':tested_source})])
            candidates = [s for s in test_symbols if s['name'] == symbol['name'] and s['kind'] == symbol['kind']]
            target = candidates[0] if len(candidates) == 1 else symbol
            code = ''.join(tested_source.splitlines(keepends=True)[target['line_start']-1:target['line_end']])
            variant = '建议版' if tested_source != file.code else '原始版'
            entry = dict(id=f'UT{number:04}', path=file.path, name=symbol['name'], status='manual', variant=variant,
                         tested_source_sha256=digest(code), note='超出独立扫描器范围，按项目测试计划在目标 IDE 验证。')
            project.unit_tests.append(entry)
            try:
                known = {'BOOL','INT','DINT','SINT','UINT','UDINT','USINT','REAL','LREAL','WORD','DWORD','BYTE'}
                independent = (len(candidates) == 1 and len(code) <= 8000 and len(code.splitlines()) <= 400
                               and symbol['kind'] != 'FUNCTION'
                               and not re.search(r'\bVAR_(?:GLOBAL|EXTERNAL)\b', code, re.I)
                               and all(v['kind'] in known for v in variables(code).values())
                               and not any(d['source'] == file.path for d in dependencies))
                if not independent:
                    continue
                if automatic_tests >= 64:
                    entry['note'] = '本轮独立测试草稿达到64个POU预算；其余按项目工程测试计划验证。'
                    continue
                automatic_tests += 1
                request = STStart(schema_version='1.0', code=code, filename='unit.st', actions=['test'],
                                  dialect=run.request.dialect, instructions=run.request.instructions)
                key = 'unit-tests/' + file.path + '/' + str(symbol['line_start']) + '/' + digest(code)
                def progress(session, **value):
                    if session:
                        run.session_id = session
                    if value.get('request_id'):
                        run.stage_requests.setdefault(key, []).append(value['request_id'])
                        run.attempt_count += 1
                    if value.get('feedback'):
                        run.validation_feedback.append(key + '：' + value['feedback'])
                    if value.get('output') is not None:
                        run.project_checkpoints[key + '/' + value['stage']] = value['output']
                    if value.get('reused'):
                        run.reused_stages.append(key)
                    persist('tests')
                progress.checkpoint = {stage:run.project_checkpoints[key+'/'+stage] for stage in ('tests',)
                                       if key+'/'+stage in run.project_checkpoints}
                result = STResult.model_validate(await asyncio.wait_for(engine.client.st_review(request, progress), limit))
                checks = validate_result(request, result)
                entry.update(status='draft', test_code=result.test_code, tests=[t.model_dump() for t in result.tests],
                             note=variant + ' POU 的独立 ST 测试草稿，未编译、未在 PLC 执行。' + checks.note)
            except (ValueError, DomainError, TimeoutError) as exc:
                entry.update(status='failed', note='单元测试草稿未完成：' + str(exc)[:1000])
            persist('tests')
        # Never silently omit regression coverage for retained patches.
        for output in project.files:
            for bug in output.bugs:
                if bug.disposition == 'fixed' and not any(bug.id in t.related_bug_ids for t in project.tests):
                    from packages.contracts.st_code import STProjectTest
                    project.tests.append(STProjectTest(title='补丁回归：' + bug.title[:100], paths=[output.path],
                        preconditions='在目标 IDE 导入 proposed 项目并按原工程任务周期运行，记录原始版与建议版。',
                        steps=['构造原文证据所述触发条件：' + bug.evidence[:450], '验证建议：' + bug.suggestion[:450],
                               '复测正常输入及相邻边界，确认接口、扫描顺序和非目标输出未改变。'],
                        expected=bug.suggestion[:800], related_bug_ids=[bug.id]))
    failed = (any(u.status != 'completed' for u in units) or integration_failed
              or any(f.errors for f in project.files) or any(t['status'] == 'failed' for t in project.unit_tests))
    run.status = 'partial' if failed else 'completed'
    run.stage = 'validation'
    bugs = [b for f in project.files for b in f.bugs]
    project.summary = (f'已处理 {len(files)} 个文件，完成 {project.completed_units}/{project.total_units} 个源码单元；'
                       f'报告 {len(bugs)+len(project.integration_findings)} 项问题，{sum(b.disposition=="fixed" for b in bugs)} 项提供局部补丁。'
                       + f'{sum(b.disposition=="not_fixed" for b in bugs)} 项未自动修复、{sum(b.disposition=="needs_context" for b in bugs)} 项待工程确认。'
                       + ('存在未完成项，可重试并复用已校验阶段。' if failed else '')
                       + '未调用 PLC 编译器或在目标 PLC 执行测试。')
    project.current_path = ''
    project.warnings = list(dict.fromkeys(project.warnings))
    # Final status transition is saved by the engine, after checking cancellation.
    return run
