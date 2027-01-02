export interface IdentityInfo {
  exists: boolean;
  user_id: string;
  display_name: string;
  job_title: string;
  team_id: string;
  local_device_id: string;
}

export interface CentralStatus {
  configured: boolean;
  url: string;
  reachable: boolean;
  status: string;
  version?: string;
  reason?: string;
}

export interface BrokerHostInfo {
  is_host: boolean;
  central_url?: string;
  bind_host?: string;
  port?: number;
  home?: string;
  team_home?: string;
}

export interface LocalPolicies {
  route_enabled: boolean;
  hook_observation_enabled: boolean;
  upload_enabled: boolean;
  share_enabled: boolean;
  workspace_index_enabled: boolean;
  artifact_index_enabled: boolean;
  owner_read_through_enabled: boolean;
  team_broker_enabled: boolean;
  snapshot_fallback_enabled: boolean;
  distill_enabled: boolean;
  remote_agent_interaction_enabled: boolean;
  collaboration_cli_permission_mode: "full_access" | "default" | string;
  allowed_personal_asset_roots: string[];
  blocked_patterns: string[];
  allowed_text_extensions: string[];
  max_read_bytes: number;
}

export interface AgentInfo {
  id: string;
  name: string;
  detected: boolean;
  cli_available: boolean;
  cli_executable: string;
  mcp_installed: boolean;
  hooks_installed: boolean;
  config_paths: string[];
  supports_cli_launch: boolean;
  restart_hint: string;
}

export interface WorkspaceRecord {
  workspace_id: string;
  root_path: string;
  display_name: string;
  enabled: boolean;
  enabled_as: string;
  vcs_root?: string;
  updated_at?: string;
}

export interface LlmSettingsData {
  status?: string;
  settings_path?: string;
  endpoint: string;
  model: string;
  api_protocol: string;
  http_protocol: string;
  cli_model: string;
  cli_supported?: boolean;
  fast_model?: string;
  deep_model?: string;
  endpoint_defaults?: Record<string, string>;
  model_defaults?: Record<string, string>;
  recommended_codemaker_hub_models?: string[];
  enabled: string;
  api_key_present: boolean;
}

export interface CodexCliStatus {
  status: string;
  reason?: string;
  executable?: string;
  default_model?: string;
}

export interface CodemakerHubStatus {
  status: string;
  reason?: string;
  endpoint?: string;
  model_count?: number;
  default_model?: string;
  latency_ms?: number;
  http_status?: number;
}

export interface LlmUsageSummary {
  status: string;
  since?: string;
  calls: number;
  ok_calls: number;
  error_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cache_hit_ratio: number;
  tasks?: Array<{
    side: string;
    task: string;
    model: string;
    tier: string;
    transport: string;
    calls: number;
    total_tokens: number;
    error_calls: number;
  }>;
}

export interface BootstrapSnapshot {
  status: string;
  version: string;
  ctx_home: string;
  team_home: string;
  sidecar_port: number;
  identity: IdentityInfo;
  central: CentralStatus;
  is_broker_host: boolean;
  broker_host: BrokerHostInfo;
  policies: LocalPolicies;
  llm_settings: LlmSettingsData;
  codex_cli: CodexCliStatus;
  codemaker_hub?: CodemakerHubStatus;
  agents: AgentInfo[];
  workspaces: WorkspaceRecord[];
  unread_notifications: number;
  local_llm_usage: LlmUsageSummary;
}

export interface SidecarServiceState {
  running: boolean;
  status: string;
  pid?: number | null;
  host?: string;
  port?: number | null;
  url?: string;
  started_at?: string;
  autostart: boolean;
  log_path: string;
  home: string;
  team_home: string;
  client_available: boolean;
  health?: Record<string, unknown> | null;
  error?: string;
}

export interface BrokerServiceState {
  is_host: boolean;
  running: boolean;
  status: string;
  pid?: number | null;
  port?: number | null;
  bind_host?: string;
  central_url?: string;
  started_at?: string;
  autostart?: boolean;
  log_path?: string;
  home?: string;
  team_home?: string;
  health?: Record<string, unknown> | null;
  error?: string;
}

export interface ServicesStatusSnapshot {
  status: string;
  close_to_tray: boolean;
  launch_on_login?: boolean;
  sidecar: SidecarServiceState;
  broker: BrokerServiceState;
}

export interface TeamProjectSummary {
  id: string;
  project_id: string;
  name: string;
  governance: string;
  workspace_ids?: string[];
}

export interface FeedbackSummary {
  helpful: number;
  outdated: number;
  inaccurate: number;
  archived: boolean;
  pinned: boolean;
  viewer_vote: string;
}

export interface WorkspaceItem {
  id: string;
  kind: "designs" | "docs" | "methods" | string;
  title: string;
  owner: string;
  owner_user_id: string;
  owner_name?: string;
  owner_role?: string;
  date: string;
  text: string;
  body?: string;
  context?: string;
  status?: string;
  status_code?: string;
  blocker?: string;
  resource_id?: string;
  resource_type?: string;
  source_format?: string;
  feedback?: FeedbackSummary;
  can_curate?: boolean;
  snapshot?: boolean;
  filename?: string;
  design_group?: string;
  related_plan_id?: string;
  documents?: Array<{
    id?: string;
    title: string;
    filename?: string;
    path?: string;
    document_role?: string;
    text?: string;
  }>;
  canonical_resource_id?: string;
  playbook_id?: string;
  playbook_kind?: "workflow" | "guardrail" | "lens" | string;
  playbook_status?: "draft" | "confirmed" | "archived" | string;
  visibility?: "project" | "team" | "private" | string;
  triggers?: string[];
  tools_used?: string[];
  skills_used?: string[];
  touched_patterns?: string[];
  error_signatures?: string[];
  stale_anchors?: string[];
  revision?: number;
  rel_path?: string;
  needs_review?: boolean;
  is_owner?: boolean;
  confirmation_state?: string;
  inferred?: boolean;
  advice?: string;
}

export interface WorkspaceMember {
  id: string;
  user: string;
  title: string;
  role: string;
  avatar: number;
  item_count?: number;
}

export interface TeamWorkspaceData {
  id: string;
  project_id: string;
  name: string;
  governance: string;
  workspace_ids: string[];
  warnings: string[];
  members: WorkspaceMember[];
  items: WorkspaceItem[];
}

export interface ProjectOverviewCounts {
  docs: number;
  designs: number;
  methods: number;
  confirmed_methods: number;
  members: number;
  inbox_pending: number;
  inbox_total: number;
  inbox_received_total?: number;
  inbox_sent_total?: number;
  conflict_overlaps: number;
}

export interface ProjectOverviewData {
  id: string;
  project_id: string;
  name: string;
  governance: string;
  workspace_ids: string[];
  warnings: string[];
  members: WorkspaceMember[];
  counts: ProjectOverviewCounts;
  recent_items: WorkspaceItem[];
  recent_inbox: InboxItem[];
}

export interface PagedDocsResponse {
  status: string;
  project_id: string;
  items: WorkspaceItem[];
  total: number;
  total_all: number;
  offset: number;
  limit: number;
  has_more: boolean;
  type_counts: Record<string, number>;
  truncated?: boolean;
  warnings?: string[];
  error?: string;
}

export interface PagedDesignsResponse {
  status: string;
  project_id: string;
  items: WorkspaceItem[];
  total: number;
  total_all: number;
  offset: number;
  limit: number;
  has_more: boolean;
  context_counts: Record<string, number>;
  truncated?: boolean;
  warnings?: string[];
  error?: string;
}

export interface PagedMethodsResponse {
  status: string;
  project_id: string;
  items: WorkspaceItem[];
  total: number;
  total_all: number;
  confirmed_count: number;
  offset: number;
  limit: number;
  has_more: boolean;
  kind_counts: Record<string, number>;
  warnings?: string[];
  error?: string;
}

export interface PagedMembersResponse {
  status: string;
  project_id: string;
  members: WorkspaceMember[];
  selected_user: string;
  items: WorkspaceItem[];
  total: number;
  kind_counts: Record<string, number>;
  offset: number;
  limit: number;
  has_more: boolean;
  error?: string;
}

export interface InboxRecipientInfo {
  user_id: string;
  display_name?: string;
  status: "pending" | "acknowledged" | "resolved" | string;
  note?: string;
  updated_at?: string;
}

export interface InboxRecipientSummary {
  total: number;
  pending: number;
  acknowledged: number;
  resolved: number;
}

export interface InboxLatestReply {
  reply_id: string;
  handoff_id: string;
  thread_id?: string;
  author_user_id: string;
  author_display_name?: string;
  summary: string;
  status_hint?: string;
  execution_agent?: string;
  created_at: string;
}

export interface ThreadHandoffNode {
  handoff_id: string;
  thread_id: string;
  title: string;
  next_action?: string;
  sender_user_id: string;
  sender_display_name?: string;
  direction: "received" | "sent" | "both" | string;
  is_sender: boolean;
  is_recipient: boolean;
  collaboration_mode: string;
  has_change_bundle?: boolean;
  recipient_status: string;
  recipients: InboxRecipientInfo[];
  recipient_summary: InboxRecipientSummary;
  created_at: string;
  is_current: boolean;
}

export interface PagedInboxResponse {
  status: string;
  viewer?: string;
  direction?: "all" | "received" | "sent" | string;
  items: InboxItem[];
  by_project?: Record<string, InboxItem[]>;
  total: number;
  total_all: number;
  pending_count: number;
  acknowledged_count: number;
  resolved_count: number;
  replied_count?: number;
  archived_count?: number;
  received_pending_count?: number;
  direction_counts?: {
    all: number;
    received: number;
    sent: number;
  };
  offset: number;
  limit: number;
  has_more: boolean;
  error?: string;
}

export interface InboxItem {
  id: string;
  handoff_id: string;
  revision: number;
  sender: string;
  sender_display_name?: string;
  direction?: "received" | "sent" | "both" | string;
  is_sender?: boolean;
  is_recipient?: boolean;
  recipients?: InboxRecipientInfo[];
  recipient_summary?: InboxRecipientSummary;
  date: string;
  created_at: string;
  last_activity_at?: string;
  title: string;
  intent_type: string;
  collaboration_mode: string;
  workspace_id: string;
  project_id: string;
  project_name: string;
  thread_id: string;
  text: string;
  next_action: string;
  recipient_status: "pending" | "acknowledged" | "resolved" | string;
  recipient_note: string;
  recipient_updated_at?: string;
  reply_count?: number;
  thread_reply_count?: number;
  thread_handoff_count?: number;
  latest_reply?: InboxLatestReply | null;
  archived?: boolean;
  archived_at?: string;
  has_change_bundle?: boolean;
  change_bundle?: ChangeBundleSummary;
}

export interface ChangeBundleSummary {
  schema?: string;
  media_id: string;
  file_name: string;
  size_bytes: number;
  repo_count: number;
  total_files: number;
  patch_files: number;
  excel_diff_files: number;
  blob_files: number;
  skipped_files: number;
  repos: Array<{
    repo_key: string;
    repo_name: string;
    branch: string;
    head_sha: string;
    file_count: number;
    sample_files: string[];
  }>;
}

export interface HandoffDetail {
  status: string;
  handoff_id: string;
  workspace_id: string;
  sender_user_id: string;
  sender_display_name?: string;
  is_sender?: boolean;
  is_recipient?: boolean;
  direction?: "received" | "sent" | "both" | string;
  recipients?: InboxRecipientInfo[];
  recipient_summary?: InboxRecipientSummary;
  recipient_status: string;
  recipient_note: string;
  archived?: boolean;
  archived_at?: string;
  created_at: string;
  thread_id: string;
  title: string;
  intent_type: string;
  collaboration_mode: string;
  sections: Array<{ title: string; content: string }>;
  materials: Array<{
    kind: string;
    media_id?: string;
    file_name?: string;
    title: string;
    size_bytes?: number;
    mime?: string;
    url: string;
  }>;
  change_bundle?: ChangeBundleSummary | null;
  thread_handoffs?: ThreadHandoffNode[];
  thread_replies: Array<{
    reply_id?: string;
    handoff_id?: string;
    thread_id?: string;
    author_user_id?: string;
    author_display_name?: string;
    summary?: string;
    details?: string;
    status_hint?: string;
    execution_agent?: string;
    execution_mode?: string;
    created_at?: string;
  }>;
}

export interface ExcelDiffCell {
  column: string;
  old_value: string;
  new_value: string;
}

export interface ExcelDiffRow {
  kind: "added" | "modified" | "deleted";
  label: string;
  cells: ExcelDiffCell[];
  raw: string;
}

export interface ExcelDiffSheet {
  name: string;
  summary: string;
  notes: string[];
  rows: ExcelDiffRow[];
}

export interface BundlePreviewData {
  status: string;
  handoff_id: string;
  media_id: string;
  extracted_dir: string;
  manifest: Record<string, unknown>;
  summary_md: string;
  patches: Array<{
    path: string;
    file_name: string;
    repo_slug: string;
    size_bytes: number;
    truncated: boolean;
    content: string;
  }>;
  excel_diffs: Array<{
    path: string;
    file_name: string;
    size_bytes: number;
    truncated: boolean;
    markdown: string;
    sheets: ExcelDiffSheet[];
  }>;
  blobs: Array<{
    path: string;
    file_name: string;
    local_path: string;
    size_bytes: number;
  }>;
}

export interface BundleProbeFileRow {
  rel_path: string;
  merge_status: string;
  conflict_hunks?: number;
}

export interface BundleProbeRepoResult {
  repo_key: string;
  repo_name: string;
  local_repo_root?: string;
  local_branch?: string;
  local_head_sha?: string;
  same_head?: boolean;
  status: string;
  reason?: string;
  patch_file_count: number;
  excel_file_count: number;
  blob_file_count: number;
  conflict_file_count: number;
  apply_failed_count?: number;
  auto_mergeable_count: number;
  skipped_limit_count?: number;
  files: BundleProbeFileRow[];
}

export interface BundleProbeData {
  status: string;
  verdict?: "clean" | "warning" | "conflict" | "no_patches" | string;
  verdict_label?: string;
  probed_file_count?: number;
  auto_mergeable_count?: number;
  conflict_file_count?: number;
  apply_failed_count?: number;
  skipped_limit_count?: number;
  excel_file_count?: number;
  blob_file_count?: number;
  missing_repo_count?: number;
  repos?: BundleProbeRepoResult[];
  elapsed_ms?: number;
  cached?: boolean;
  error?: string;
}

export interface PendingNotificationItem {
  event_key: string;
  status: string;
  received_at: string;
  notification: Record<string, unknown>;
}

export interface LocalStorageStats {
  mcp_root: string;
  total_bytes: number;
  releases_bytes: number;
  client_releases_bytes: number;
  workbench_bytes: number;
  staging_bytes: number;
  release_dirs: number;
  client_release_dirs: number;
  reclaimable_dirs: number;
  reclaimable_bytes: number;
}

export interface UpdateArtifactInfo {
  filename: string;
  sha256: string;
  size_bytes: number;
  release_id: string;
  download_path: string;
}

export interface UpdateProgressPayload {
  stage: string;
  message: string;
  percent: number;
}

export interface AutoUpdateEventPayload {
  status: "started" | "updated" | "relaunching" | "error" | "paused_loop_guard" | string;
  build_number?: number;
  version?: string;
  workbench_updated?: boolean;
  client_updated?: boolean;
  workbench_needs_update?: boolean;
  client_needs_update?: boolean;
  reason?: string;
}

export interface UpdateCheckResult {
  status: string;
  update_available: boolean;
  workbench_needs_update?: boolean;
  client_needs_update?: boolean;
  download_bytes?: number;
  auto_update?: boolean;
  auto_update_paused?: boolean;
  reason?: string;
  local?: {
    workbench_exe: string;
    workbench_sha256: string;
    workbench_version: string;
    workbench_build_number: number;
    workbench_release_id: string;
    workbench_using_fixed_path: boolean;
    client_installed: boolean;
    client_exe: string;
    client_version: string;
    client_release_id: string;
    client_build_number: number;
  };
  remote?: {
    version: string;
    build_number: number;
    published_at: string;
    notes: string;
    platform: string;
    artifacts?: {
      workbench?: UpdateArtifactInfo;
      client?: UpdateArtifactInfo;
    };
  };
  storage?: LocalStorageStats;
}

export interface ValueLedgerEvent {
  ts: string;
  category: string;
  title: string;
  author?: string;
  why?: string;
  workspace?: string;
  goal?: string;
}

export interface ImpactResourceItem {
  resource_id: string;
  title: string;
  resource_kind: string;
  teammates_count: number;
  reuse_count: number;
  last_used_at: string;
}

export interface ValueDailyPoint {
  date: string;
  label: string;
  context_recalls: number;
  conflicts_checked: number;
  conflicts_detected: number;
  quick_launches: number;
}

export interface ValueCategorySlice {
  category: string;
  count: number;
}

export interface ValueSummaryResponse {
  status: string;
  window_days: number;
  local: {
    window_days: number;
    totals: Record<string, number>;
    totals_30d?: Record<string, number>;
    daily_series?: ValueDailyPoint[];
    category_breakdown?: ValueCategorySlice[];
    recent_events: ValueLedgerEvent[];
    updated_at?: string;
  };
  team_impact: {
    window_days: number;
    unique_teammates_helped: number;
    total_reuses: number;
    top_resources: ImpactResourceItem[];
    reachable: boolean;
  };
}

export interface QuickLaunchWorkspaceOption {
  workspace_id: string;
  display_name: string;
  root_path: string;
  project_key: string;
  project_id: string;
  project_name: string;
  aliases: string[];
  member_user_ids: string[];
  is_active_project: boolean;
}

export interface QuickLaunchMemberOption {
  user_id: string;
  display_name: string;
  job_title: string;
  role: string;
  project_ids: string[];
  workspace_ids: string[];
  in_active_project: boolean;
  is_self: boolean;
}

export interface QuickLaunchSessionOption {
  session_id: string;
  agent: string;
  title: string;
  preview: string;
  workspace_path: string;
  workspace_id: string;
  workspace_name: string;
  updated_at: string;
  updated_epoch: number;
  supports_native_resume: boolean;
}

export interface QuickLaunchOptionsResponse {
  status: string;
  viewer: string;
  active_project_id: string;
  agent: string;
  workspaces: QuickLaunchWorkspaceOption[];
  members: QuickLaunchMemberOption[];
  sessions: QuickLaunchSessionOption[];
}

export interface QuickLaunchResponse {
  status: string;
  agent?: string;
  label?: string;
  prompt_text?: string;
  clipboard_copied?: boolean;
  resolved_workspace_path?: string;
  resolved_workspace_name?: string;
  resumed_session_id?: string;
  session_context_attached?: boolean;
  reason?: string;
  error?: string;
}

export interface ManagedProjectRecord {
  project_id: string;
  display_name: string;
  aliases: string[];
  workspace_ids: string[];
  repo_fingerprints: string[];
  governance_state: "public" | "private" | string;
  access_principals: string[];
  access_mode: "team" | "owner_only" | "restricted" | string;
  allowed_user_ids: string[];
  maintainer_user_ids: string[];
  member_user_ids: string[];
  status: "active" | "archived" | string;
  created_by: string;
  created_at: string;
  updated_at: string;
  can_manage: boolean;
  is_owner: boolean;
}

export interface WorkspaceBindingInfo {
  workspace_id: string;
  display_name: string;
  root_path: string;
  enabled: boolean;
  matched_project_id: string;
  matched_project_name: string;
  matched_by: string;
}

export interface ManagedProjectsResponse {
  status: string;
  viewer: string;
  is_admin: boolean;
  admin_user_ids: string[];
  projects: ManagedProjectRecord[];
  workspace_bindings: WorkspaceBindingInfo[];
  error?: string;
}

export interface CentralUserEntry {
  user_id: string;
  display_name: string;
  job_title: string;
  team_id: string;
  active_endpoints: number;
  is_admin: boolean;
}

export interface AccountRenameResponse {
  status: string;
  dry_run?: boolean;
  old_user_id?: string;
  new_user_id?: string;
  is_self?: boolean;
  reason?: string;
  ai_message?: string;
  preview?: {
    projects: number;
    project_ids?: string[];
    active_endpoints: number;
    playbooks: number;
    designs: number;
    resources?: number;
    handoffs_sent: number;
    handoffs_received: number;
    handoff_replies?: number;
    is_admin?: boolean;
  };
  migrated?: Record<string, unknown>;
  other_active_endpoints?: string[];
}
