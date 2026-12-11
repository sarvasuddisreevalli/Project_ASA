import { useOutletContext } from "react-router-dom";
import type { Workspace, User } from "../types";
export type WorkspaceContext = {
  data: Workspace;
  user: User;
  refresh: () => Promise<void>;
  base: string;
  notify: (s: string) => void;
};
export const useWorkspace = () => useOutletContext<WorkspaceContext>();
