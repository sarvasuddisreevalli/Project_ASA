export type Provider = "ollama" | "openai";
export type Config = {
  stack: string;
  provider: Provider;
  model: string;
  lat: number | null;
  lng: number | null;
  serverLocation: string;
  compact: boolean;
  notifications: boolean;
};
export type Project = {
  id: number;
  name: string;
  demo: boolean;
  repo: string;
  config: Config;
  last: { time: string; count: number; score: number } | null;
};
export type User = { id: number; name: string; email: string };
export type Finding = {
  id: string;
  title: string;
  severity: string;
  category: string;
  path: string;
  line: number;
  evidence: string;
  solution: string;
};
export type Scan = {
  id: number;
  time: string;
  duration: number;
  findings: Finding[];
  score: number;
};
export type Run = Omit<Scan, "findings"> & { count: number };
export type Incident = {
  requests: number | null;
  id: number;
  time: string;
  ip: string;
  location: string;
  category: string;
  status: string;
  severity: string;
  source: string;
  lat: number | null;
  lng: number | null;
  target: string;
};
export type Message = { role: "user" | "assistant"; content: string };
export type Workspace = {
  project: Project;
  scan: Scan | null;
  history: Run[];
  files: string[];
  events: Incident[];
  chats: Message[];
};
export type Source = { path: string; body: string };
export type ImportLimits = {
  maxFiles: number;
  maxFileBytes: number;
  maxTotalBytes: number;
  requestLimitBytes: number;
};
export type Proposal = {
  id: number;
  path: string;
  original: string;
  updated: string;
  explanation: string;
};
