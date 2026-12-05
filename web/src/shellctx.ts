/* What the shell knows and the screens inside it may ask for, without every screen being handed it as props. */
import { createContext, useContext } from "react";
import type { Route, State } from "./types";

export interface ShellApi {
  owner: string;
  state: State | null;
  route: Route;
  go: (r: Route) => void;
  paused: boolean;
  live: boolean;
  /** Open the command palette. */
  palette: () => void;
}

export const ShellCtx = createContext<ShellApi>({ owner: "", state: null, route: { kind: "chat" }, go: () => undefined, paused: false, live: true, palette: () => undefined });
export const useShell = (): ShellApi => useContext(ShellCtx);

/** "the owner" (the bot's fallback) reads badly in a greeting; use the name only when it is one. */
export const firstName = (owner: string): string => (!owner || owner === "the owner" ? "" : owner.trim().split(/\s+/)[0]);
