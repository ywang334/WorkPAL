import {useMemo, useState} from 'react';
import type {Schema} from './workpal-api';

export function RequirementsDocument({result}: {result: Schema['ControlRequirements']}) {
  const [selected, setSelected] = useState('');
  const evidence = useMemo(
    () => new Map(result.evidence_records.map(item => [item.evidence_id, item])),
    [result.evidence_records],
  );
  const document = result.document;
  if (!document) return null;
  const index = Math.max(0, document.sections.findIndex(section => section.key === selected));
  const current = document.sections[index];

  return <article className="rq-document ap-doc" aria-label="测控需求说明书">
    <nav className="rq-document-nav" aria-label="需求章节目录">
      {document.sections.map((section, i) =>
        <button type="button" key={section.key} aria-current={i === index} onClick={() => setSelected(section.key)}>
          {i + 1}. {section.title}
        </button>)}
    </nav>
    <article aria-label="需求正文">
      <header>
        <h2>{document.title}</h2>
        <p>{document.scope}</p>
      </header>
      {current && <section key={current.key} className="rq-document-section">
        <h3>{index + 1}. {current.title}</h3>
        {current.blocks.map((block, i) => <div className="rq-document-block" key={i}>
          {block.heading && (block.level === 3 ? <h5>{block.heading}</h5> : <h4>{block.heading}</h4>)}
          {block.kind === 'table' && block.text && <p>{block.text}</p>}
          {block.kind === 'prose' ? block.text.split('\n').filter(Boolean).map((text, n) => <p key={n}>{text}</p>)
            : <div className="rq-document-table">
              <table>
                <thead><tr>{block.columns.map((column, n) => <th scope="col" key={n}>{column}</th>)}</tr></thead>
                <tbody>{block.rows.map((row, n) => <tr key={n}>{row.map((cell, m) => <td key={m}>{cell}</td>)}</tr>)}</tbody>
              </table>
            </div>}
          <details className="rq-document-sources">
            <summary>查看依据</summary>
            {block.source_ids.map(id => {
              const source = evidence.get(document.source_index[String(id)]);
              return source ? <blockquote key={id}><strong>{source.source_file} · {source.locator}</strong><p>{source.excerpt}</p></blockquote> : null;
            })}
          </details>
        </div>)}
      </section>}
    </article>
  </article>;
}
