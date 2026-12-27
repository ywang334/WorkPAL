import {useEffect, useLayoutEffect, useState} from "react";
import type {Resource, WorkspaceFile} from "./workpal-api";

type Draft = {text: string; files: WorkspaceFile[]; skill: string | null};
type Drafts = Map<string, Draft>;
const empty: Draft = {text: "", files: [], skill: null};
const storageKey = "workpal.chat-drafts";

export function clearStoredDrafts() {
  try { sessionStorage.removeItem(storageKey); } catch { /* Storage may be disabled. */ }
}

function restore(owner: string): Drafts {
  const drafts: Drafts = new Map();
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || "null");
    if (saved?.owner === owner && Array.isArray(saved.items)) {
      for (const [id, draft] of saved.items) {
        if (typeof id === "string" && typeof draft?.text === "string" &&
            Array.isArray(draft.files) && draft.files.every((f: WorkspaceFile) =>
              typeof f?.id === "string" && typeof f.name === "string" && typeof f.size === "number") &&
            (draft.skill === null || typeof draft.skill === "string")) drafts.set(id, draft);
      }
    }
  } catch { /* Keep the composer usable when browser storage is unavailable. */ }
  return drafts;
}

function put(items: Drafts, id: string, draft: Draft) {
  if (draft.text || draft.files.length || draft.skill) items.set(id, draft);
  else items.delete(id);
}

export function useChatDrafts(owner: string | null | undefined, id: string, skills: Resource[]) {
  const [state, setState] = useState<{owner: string; items: Drafts} | null>(null);
  useLayoutEffect(() => {
    if (owner === null) clearStoredDrafts();
    setState(owner ? {owner, items: restore(owner)} : null);
  }, [owner]);

  useEffect(() => {
    if (!state || state.owner !== owner) return;
    try {
      if (state.items.size) {
        sessionStorage.setItem(storageKey, JSON.stringify({owner, items: [...state.items]}));
      } else clearStoredDrafts();
    } catch {
      // Quota errors must not restore an outdated draft or discard live input.
      clearStoredDrafts();
    }
  }, [state, owner]);

  const current = (state && state.owner === owner && state.items.get(id)) || empty;
  function edit(change: (items: Drafts) => void) {
    setState(previous => {
      if (!previous || previous.owner !== owner) return previous;
      const items = new Map(previous.items);
      change(items);
      return {owner, items};
    });
  }
  function update(change: (draft: Draft) => Draft) {
    edit(items => put(items, id, change(items.get(id) ?? empty)));
  }
  return {
    draft: current.text,
    attachments: current.files,
    selectedSkill: skills.find(s => s.id === current.skill && !s.archived && s.published_version > 0) ?? null,
    hasDraft: (key: string) => state?.owner === owner && !!state?.items.has(key),
    setDraft: (text: string) => update(d => ({...d, text})),
    setAttachments: (change: (files: WorkspaceFile[]) => WorkspaceFile[]) =>
      update(d => ({...d, files: change(d.files)})),
    setSelectedSkill: (skill: Resource | null) => update(d => ({...d, skill: skill?.id ?? null})),
    removeFiles: (ids: Set<string>) => edit(items => {
      for (const [key, draft] of items) {
        const files = draft.files.filter(f => !ids.has(f.id));
        if (files.length !== draft.files.length) put(items, key, {...draft, files});
      }
    }),
    remove: (key: string) => edit(items => items.delete(key)),
    // A newly created conversation owns the draft even if the first POST fails.
    moveTo: (key: string) => edit(items => {
      if (items.get(id) !== current) return;
      items.delete(id);
      put(items, key, current);
    }),
    // A late acknowledgement may clear only the exact draft submitted.
    sent: (key = id, textOnly = false) => edit(items => {
      if (items.get(key) === current) put(items, key, textOnly ? {...current, text: ""} : empty);
    }),
  };
}
