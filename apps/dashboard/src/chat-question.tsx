import {useId, useRef, useState} from "react";
import {workpalApi, type Schema} from "./workpal-api";

type Choice = {selected: string[]; text: string};
function values(choice: Choice) {
  const extra = choice.text.trim();
  return extra ? Array.from(new Set([...choice.selected, extra])) : choice.selected;
}

export function ChatQuestion({execution, request}: {
  execution: string;
  request: Schema["PendingQuestion"];
}) {
  const name = useId();
  const heading = useRef<HTMLHeadingElement>(null);
  const [step, setStep] = useState(0);
  const [choices, setChoices] = useState<Choice[]>(() =>
    request.questions.map(() => ({selected: [], text: ""})));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const item = request.questions[step], choice = choices[step];
  const count = choices.length;
  const last = step + 1 === count;
  function change(next: Choice) {
    setError("");
    setChoices(old => old.map((c, i) => i === step ? next : c));
  }
  function move(to: number) {
    setStep(to);
    setError("");
    requestAnimationFrame(() => heading.current?.focus({preventScroll:true}));
  }
  async function send(answers: Schema["QuestionReply"]["answers"]) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await workpalApi("/executions/" + encodeURIComponent(execution) + "/questions/" +
        encodeURIComponent(request.id), {answers});
      // The execution feed also removes resolved cards in other tabs.
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  }
  return <section className="wp-question" aria-labelledby={name} aria-busy={busy}>
    <header>
      <span>{item?.header || "确认问题"}</span>
      {count > 1 && <span>{step + 1} / {count}</span>}
    </header>
    <h3 id={name} ref={heading} tabIndex={-1} aria-live="polite">
      {item?.question || "暂时没有可显示的问题，可跳过本次提问。"}
    </h3>
    {item && <div key={step} className="wp-question-body" role="group" aria-labelledby={name}>
      {item.multiple && <small>可多选</small>}
      {item.options.map((option, index) => {
        const checked = choice.selected.includes(option.label);
        return <label className={checked ? "chosen" : ""} key={index}>
          <input name={name} type={item.multiple ? "checkbox" : "radio"} checked={checked}
            disabled={busy} onChange={() => change(item.multiple ? {
              ...choice, selected: checked
                ? choice.selected.filter(label => label !== option.label)
                : [...choice.selected, option.label],
            } : {selected:[option.label], text:""})}/>
          <span>{option.label}{option.description && <small>{option.description}</small>}</span>
        </label>;
      })}
      {item.custom !== false && <textarea rows={1} aria-label="自定义回答" value={choice.text}
        placeholder={item.options.length ? item.multiple ? "还可以填写其他选项" : "或填写自己的答案" : "填写你的答案"}
        disabled={busy} onChange={e => change({
          text:e.target.value, selected:item.multiple ? choice.selected : [],
        })}/>}
    </div>}
    {error && <p role="alert" className="wp-interruption">{error}</p>}
    <footer>
      <button type="button" disabled={busy} onClick={()=>void send(null)}
        title="告知助手跳过此次提问，继续当前任务">{count>1 ? "跳过本组" : "跳过"}</button>
      {step > 0 && <button type="button" disabled={busy} onClick={()=>move(step-1)}>上一题</button>}
      {item && <button type="button" className="of-primary" disabled={busy || !values(choice).length}
        onClick={()=>last ? void send(choices.map(values)) : move(step+1)}>
        {busy ? "提交中…" : last ? "提交回答" : "下一题"}
      </button>}
    </footer>
  </section>;
}
