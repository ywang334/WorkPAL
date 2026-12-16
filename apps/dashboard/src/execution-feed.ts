import {useEffect, useRef} from "react";
import {ApiError, isTransientReadError, workpalApi, terminal, type Execution} from "./workpal-api";

type Update = {execution?: Execution; text?: string; activity?: Execution["activity"]};
type Receive = (value:Execution, current:()=>boolean)=>void | Promise<void>;

// A single subscription owns progress, public text and terminal state. HTTP reads
// are a fallback while the stream is unavailable, including buffering proxies.
export function useExecutionFeed(run:Execution|null, receive:Receive, fail:(message:string)=>void) {
  const callbacks = useRef({receive, fail});
  callbacks.current = {receive, fail};
  const id = run && !terminal.has(run.status) ? run.id : undefined;
  useEffect(()=>{
    if (!id || !run) return;
    const path = "/executions/" + encodeURIComponent(id);
    const source = new EventSource("/api/v1" + path + "/output");
    let alive = true, finishing = false, timer = 0, revision = 0, reading = false;
    let state:Execution = run;
    const current = ()=>alive;
    const schedule = (delay:number)=>{
      window.clearTimeout(timer);
      if(alive) timer = window.setTimeout(read, delay);
    };
    const deliver = async (event:Update, disconnected=false)=>{
      if(!alive || finishing || (event.execution && event.execution.id !== id)) return;
      const next = event.execution ?? state;
      // A buffered stream can trail a fresh HTTP read after reconnecting.
      if(!terminal.has(next.status) && (next.events.length < state.events.length ||
        (state.status === "running" && next.status === "queued"))) return;
      finishing = terminal.has(next.status);
      const liveText = event.text?.trim() ? event.text : state.liveText;
      state = finishing ? next : {...next, liveText, activity:event.activity ?? next.activity, disconnected};
      try {
        await callbacks.current.receive(state,current);
        if(finishing) {
          source.close();
          window.clearTimeout(timer);
        }
      } catch(error) {
        finishing = false;
        if(alive) schedule(1500);
        if(alive && !isTransientReadError(error)) callbacks.current.fail((error as Error).message);
      }
    };
    async function read() {
      if(!alive || reading || finishing) return;
      const started = revision;
      reading = true;
      try {
        const value = await workpalApi<Execution>(path);
        if(alive && started === revision) await deliver({execution:value});
      } catch(error) {
        if(alive && error instanceof ApiError && [401,403,404].includes(error.status)){
          source.close();
          alive = false;
          callbacks.current.fail(error.message);
        }
      } finally {
        reading = false;
        if(alive && !finishing && started === revision) schedule(2000);
      }
    }
    source.onmessage = event=>{
      try {
        const update:Update = JSON.parse(event.data);
        if(update.execution) {
          revision++;
          schedule(15000);
        }
        void deliver(update);
      } catch {schedule(500);}
    };
    source.onerror = ()=>{
      if(!alive || finishing) return;
      void deliver({}, true);
      schedule(900);
    };
    schedule(2500);
    return ()=>{alive=false;window.clearTimeout(timer);source.close();};
  },[id]);
}

