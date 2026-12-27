import {useLayoutEffect, useRef, useState} from "react";
import {createPortal} from "react-dom";
import type {Conversation} from "./workpal-api";
import {Icon} from "./workpal-chat";

type Props={items:Conversation[];current:string|undefined;onOpen:(item:Conversation)=>void;
  hasDraft:(id:string)=>boolean;
  onRename:(item:Conversation)=>void;onDelete:(item:Conversation)=>void};
type OpenMenu={item:Conversation;anchor:HTMLButtonElement};

export function conversationLabel(title:string) {
  const firstLine=title.trim().split(/\r?\n/,1)[0];
  return firstLine.replace(/^#{1,6}\s+/, "").replace(/^\*\*(.+)\*\*$/, "$1") || title;
}

export function RecentChats({items,current,hasDraft,onOpen,onRename,onDelete}:Props){
  const [menu,setMenu]=useState<OpenMenu|null>(null);
  const panel=useRef<HTMLDivElement>(null);
  useLayoutEffect(()=>{
    const popup=panel.current;
    if(!menu||!popup)return;
    const {anchor}=menu;
    const scroller=anchor.closest(".of-sidebar-scroll");
    const position=()=>{
      const a=anchor.getBoundingClientRect(), bounds=scroller?.getBoundingClientRect();
      if(!anchor.isConnected || a.width===0 || (bounds && (a.bottom<=bounds.top || a.top>=bounds.bottom))){
        setMenu(null);
        return;
      }
      const gap=5, inset=8;
      const left=Math.max(inset,Math.min(a.right-popup.offsetWidth,window.innerWidth-popup.offsetWidth-inset));
      const top=a.bottom+gap+popup.offsetHeight<=window.innerHeight-inset
        ? a.bottom+gap : Math.max(inset,a.top-popup.offsetHeight-gap);
      popup.style.left=left+"px"; popup.style.top=top+"px";
    };
    const outside=(event:Event)=>{
      const target=event.target as Node;
      if(!popup.contains(target)&&!anchor.contains(target))setMenu(null);
    };
    const escape=(event:KeyboardEvent)=>{
      if(event.key==="Escape"){event.preventDefault();setMenu(null);anchor.focus({preventScroll:true});}
    };
    position();
    popup.querySelector("button")?.focus({preventScroll:true});
    window.addEventListener("resize",position);
    document.addEventListener("scroll",position,true);
    document.addEventListener("pointerdown",outside,true);
    document.addEventListener("focusin",outside);
    document.addEventListener("keydown",escape);
    return ()=>{
      window.removeEventListener("resize",position);
      document.removeEventListener("scroll",position,true);
      document.removeEventListener("pointerdown",outside,true);
      document.removeEventListener("focusin",outside);
      document.removeEventListener("keydown",escape);
    };
  },[menu]);
  const recent=items.filter(c=>c.title!=="新任务"||hasDraft(c.id));
  if(!recent.length)return null;
  return <section className="wp-recent" aria-label="最近对话">
    <header><h2>最近</h2></header>
    {recent.map(item=><div key={item.id} className={"wp-recent-row"+(item.id===current?" active":"")}>
      <button type="button" className="wp-recent-title" title={item.title==="新任务"?item.agent_title:item.title} onClick={()=>{setMenu(null);onOpen(item);}}>{item.title==="新任务"?item.agent_title+" · 草稿":conversationLabel(item.title)}</button>
      <button type="button" className="wp-row-more" aria-label={item.title+"的更多操作"} aria-expanded={menu?.item.id===item.id} aria-controls={menu?.item.id===item.id?"recent-chat-actions":undefined} onClick={e=>setMenu(menu?.item.id===item.id?null:{item,anchor:e.currentTarget})}><Icon name="dots"/></button>
    </div>)}
    {menu&&createPortal(<div className="wp-row-menu" id="recent-chat-actions" role="group" aria-label="对话操作" ref={panel}>
      <button type="button" onClick={()=>{setMenu(null);onRename(menu.item);}}><Icon name="compose"/>重命名</button>
      <button type="button" className="wp-delete" onClick={()=>{setMenu(null);onDelete(menu.item);}}><Icon name="trash"/>删除对话</button>
    </div>,menu.anchor.closest(".workpal-root")??document.body)}
  </section>;
}
