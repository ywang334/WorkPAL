import {useEffect, useMemo, useRef, useState} from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {workpalApi, type Schema} from './workpal-api';

type ProjectFile = Schema['SoftwareProjectFile'];
type Preview = Schema['SoftwareFilePreview'];
type TreeNode = {name: string; path: string; children?: Map<string, TreeNode>};

function buildTree(files: ProjectFile[]) {
  const root = new Map<string, TreeNode>();
  for (const file of files) {
    let siblings = root;
    let path = '';
    const names = file.path.split('/');
    names.forEach((name, index) => {
      path = path ? `${path}/${name}` : name;
      let node = siblings.get(name);
      if (!node) {
        node = {name, path, children: index < names.length - 1 ? new Map() : undefined};
        siblings.set(name, node);
      }
      if (node.children) siblings = node.children;
    });
  }
  return root;
}

function FileTree({nodes, selected, onSelect}: {
  nodes: Map<string, TreeNode>; selected: string; onSelect: (path: string) => void;
}) {
  const ordered = [...nodes.values()].sort((a, b) =>
    Number(!!b.children) - Number(!!a.children) || a.name.localeCompare(b.name));
  return <ul>{ordered.map(node => <li key={node.path}>
    {node.children ? <details open>
      <summary title={node.path}>{node.name}</summary>
      <FileTree nodes={node.children} selected={selected} onSelect={onSelect}/>
    </details> : <button type="button" aria-current={node.path === selected} title={node.path}
      onClick={() => onSelect(node.path)}>{node.name}</button>}
  </li>)}</ul>;
}

function WorkbookPreview({preview}: {preview: Preview}) {
  const [index, setIndex] = useState(0);
  const sheet = preview.sheets?.[index];
  const [header, ...rows] = sheet?.rows || [];
  return <>
    {(preview.sheets?.length || 0) > 1 && <label className="ap-workbook-sheet">工作表
      <select value={index} onChange={e => setIndex(Number(e.target.value))}>
        {preview.sheets?.map((item, i) => <option key={item.name} value={i}>{item.name}</option>)}
      </select>
    </label>}
    {header ? <div className="ap-table"><table aria-label={sheet?.name}>
      <thead><tr>{header.map((cell, i) => <th key={i}>{cell}</th>)}</tr></thead>
      <tbody>{rows.map((row, i) => <tr key={i}>{row.map((cell, j) => <td key={j}>{cell}</td>)}</tr>)}</tbody>
    </table></div> : <p className="ap-muted">此工作表为空。</p>}
    {sheet?.truncated && <p className="ap-muted">此处仅展示工作表的部分内容。</p>}
  </>;
}

function MarkdownPreview({text}: {text: string}) {
  return <div className="ap-project-markdown">
    <ReactMarkdown remarkPlugins={[remarkGfm]} skipHtml>{text}</ReactMarkdown>
  </div>;
}

export function SoftwareProjectView({version}: {version: Schema['SoftwareVersion']}) {
  const base = `/software/tasks/${version.task_id}/versions/${version.version_id}`;
  const codeFiles = useMemo(() => Object.keys(version.result.files).map(path => ({path})), [version.result.files]);
  const [selected, setSelected] = useState(codeFiles[0]?.path || '');
  const [manifest, setManifest] = useState<Schema['SoftwareProjectFiles'] | null>(null);
  const [manifestError, setManifestError] = useState(false);
  const [loaded, setLoaded] = useState<{path: string; preview?: Preview} | null>(null);
  const readmeSection = useRef<HTMLElement>(null);
  const files: ProjectFile[] = manifest?.items || codeFiles;
  const tree = useMemo(() => buildTree(files), [files]);
  const path = files.some(file => file.path === selected) ? selected : files[0]?.path || '';
  const file = files.find(item => item.path === path);
  const inline = Object.prototype.hasOwnProperty.call(version.result.files, path) ? version.result.files[path] : undefined;
  const isReadme = path === 'README.md' && typeof manifest?.readme === 'string';
  const current = loaded?.path === path ? loaded : null;

  useEffect(() => {
    let alive = true;
    workpalApi<Schema['SoftwareProjectFiles']>(`${base}/files`).then(value => {
      if (alive) setManifest(value);
    }).catch(() => { if (alive) setManifestError(true); });
    return () => { alive = false; };
  }, [base]);

  useEffect(() => {
    if (!path || inline !== undefined || isReadme) return;
    let alive = true;
    workpalApi<Preview>(`${base}/file-preview?path=${encodeURIComponent(path)}`).then(preview => {
      if (alive) setLoaded({path, preview});
    }).catch(() => { if (alive) setLoaded({path}); });
    return () => { alive = false; };
  }, [base, inline, isReadme, path]);

  const preview = current?.preview;
  return <div className="ap-code">
    <nav className="ap-project-files" aria-label="项目文件树">
      <h3>项目文件</h3>
      {tree.size > 0 && <FileTree nodes={tree} selected={path} onSelect={nextPath => {
        setSelected(nextPath);
        if (nextPath === 'README.md') {
          requestAnimationFrame(() => readmeSection.current?.scrollIntoView({block: 'start'}));
        }
      }}/>}
      {!manifest && <p className="ap-muted">{manifestError ? '完整文件树读取失败。' : '正在读取项目文件…'}</p>}
    </nav>
    {path && !isReadme && <section className="ap-file-preview" aria-label="文件预览">
      <header><h3>{path}</h3>{file?.download_url && <a href={file.download_url} download>下载此文件</a>}</header>
      {inline !== undefined && <pre className="ap-source-code"><code>{inline}</code></pre>}
      {current && !preview && inline === undefined && <p className="ap-error" role="alert">文件预览读取失败。</p>}
      {preview?.kind === 'text' && <pre className="ap-source-code"><code>{preview.content}</code></pre>}
      {preview?.kind === 'markdown' && <MarkdownPreview text={preview.content || ''}/>}
      {preview?.kind === 'workbook' && <WorkbookPreview key={path} preview={preview}/>}
      {preview?.kind === 'binary' && <p className="ap-muted">{file?.download_url ? '下载此文件查看完整内容。' : '此文件可在项目 ZIP 中查看。'}</p>}
      {inline === undefined && !current && <p className="ap-muted" role="status">正在加载文件…</p>}
      {preview?.truncated && <p className="ap-muted">此处仅展示部分内容。</p>}
    </section>}
    {typeof manifest?.readme === 'string' && <section ref={readmeSection} className="ap-project-readme" aria-label="README.md">
      <header><h3>README.md</h3></header>
      <MarkdownPreview text={manifest.readme}/>
      {manifest.readme_truncated && <p className="ap-muted">此处仅展示部分内容。</p>}
    </section>}
  </div>;
}
