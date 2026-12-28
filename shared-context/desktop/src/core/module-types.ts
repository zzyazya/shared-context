import type { ComponentType } from "react";
import type { LucideIcon } from "lucide-react";

export type ModuleSection = "workspace" | "knowledge" | "settings" | "host";
export type ModuleLayout = "split" | "full" | "settings";

export interface AppCapabilities {
  hasIdentity: boolean;
  isBrokerHost: boolean;
  sidecarRunning: boolean;
  brokerReachable: boolean;
  activeProjectId: string | null;
}

export interface BadgeSnapshot {
  unreadInbox: number;
  pendingNotifications: number;
  conflictFiles: number;
  sidecarRunning: boolean;
  brokerHostRunning: boolean;
  isBrokerHost: boolean;
  updateAvailable?: boolean;
}

export interface ModuleBadge {
  count?: number;
  dot?: boolean;
  tone?: "accent" | "success" | "warning" | "danger";
}

export interface WorkbenchTabState {
  tabId: string;
  moduleId: string;
  title: string;
  params?: Record<string, string>;
  pinned?: boolean;
}

export interface WorkbenchActionContext {
  openTab: (moduleId: string, params?: Record<string, string>, customTitle?: string) => void;
  closeTab: (tabId: string) => void;
  refreshAll: () => Promise<void>;
  toggleTheme: () => void;
  notify: (message: string, tone?: "info" | "success" | "warning" | "danger") => void;
}

export interface CommandContribution {
  id: string;
  title: string;
  subtitle?: string;
  keywords?: string[];
  shortcut?: string;
  when?: (caps: AppCapabilities) => boolean;
  run: (ctx: WorkbenchActionContext) => void | Promise<void>;
}

export interface ModuleViewProps {
  tab: WorkbenchTabState;
}

export interface WorkbenchModule {
  id: string;
  section: ModuleSection;
  title: string;
  shortTitle?: string;
  description?: string;
  icon: LucideIcon;
  order: number;
  layout: ModuleLayout;
  pinned?: boolean;
  showInRail?: boolean;
  availableWhenSidecarStopped?: boolean;
  shortcut?: string;
  visibility?: (caps: AppCapabilities) => boolean;
  badge?: (snapshot: BadgeSnapshot) => ModuleBadge | null;
  component: ComponentType<ModuleViewProps>;
  commands?: CommandContribution[];
}

export const SECTION_LABELS: Record<ModuleSection, string> = {
  workspace: "协作空间",
  knowledge: "知识与团队",
  settings: "本机与服务",
  host: "主机管理",
};

export const SECTION_ORDER: ModuleSection[] = ["workspace", "knowledge", "settings", "host"];
