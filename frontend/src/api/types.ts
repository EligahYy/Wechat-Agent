export type Role = "merchant" | "provider" | "platform" | "unknown";
export type CloudRegion = "eu" | "us";
export type CloudRole = "admin" | "rep";

export type CloudUserPublic = {
  user_id: string;
  username: string;
  display_name: string;
  role: CloudRole;
  allowed_regions: CloudRegion[];
  active: boolean;
  created_at?: string;
  updated_at?: string;
  owned_company_count?: number;
  eu_company_count?: number;
  us_company_count?: number;
};

export type CloudCollectorSummary = {
  collector_wxid: string;
  display_name: string;
  owner_user_id?: string | null;
  owner_display_name?: string;
  default_region: CloudRegion;
  status: string;
  wechat_version?: string;
  client_os?: string;
  client_hostname?: string;
  last_heartbeat_at: string | null;
  last_push_at: string | null;
  pushed_today_count: number;
  last_error?: string;
  active?: boolean;
};

export type CloudCollectorOnboardingResponse = {
  bind_token: string;
  server_origin: string;
  install_command: string;
  command_download_url: string;
  collectors: CloudCollectorSummary[];
};

export type CloudBlacklistEntry = {
  target_type: "contact" | "conversation";
  target_id: string;
  display_hint: string;
  reason: string;
  added_by: string;
  policy_version: number;
  active: boolean;
  updated_at: string;
};

export type CloudRegionConfig = {
  region: CloudRegion;
  label: string;
  default_receiver_user_id: string | null;
  default_receiver_display_name?: string;
  order_prefix_pattern?: string;
  channels?: string[];
};

export type ContactKey = { account_id: string; contact_id: string };
export type ProfileStatus = "no_data" | "pending" | "attempt_failed" | "no_findings" | "manual" | "ready" | "incomplete" | "needs_update";
export type OrganizationStatus = "queued" | "syncing" | "organizing" | "stop_requested" | "stopped" | "paused"
  | "no_findings" | "source_incomplete" | "failed" | "updated" | "unchanged" | "partial" | "not_applicable";
export type Contact = {
  key: ContactKey;
  business_scope: {included:boolean;reasons:string[];provisional:boolean;version:number};
  display_name: string;
  display_name_source: string;
  copy_name: string | null;
  name_status: "current" | "scoped" | "historical" | "last_known" | "missing";
  name_scope: string | null;
  name_conflict: boolean;
  name_reason: string | null;
  metadata_current: boolean;
  metadata_seen_at: string | null;
  role: Role;
  role_version: number;
  role_source?: "manual" | "ai" | "rule" | "unknown";
  role_locked?: boolean;
  role_reason?: string;
  sources: {
    conversation_id: string;
    kind: "private" | "group";
    title: string | null;
    provenance: "session" | "metadata_candidate" | "group_directory" | "unknown";
    has_messages: boolean;
    title_state?: "known" | "empty" | "unreadable" | "unknown";
  }[];
  last_message_at: string | null;
  last_business_at: string | null;
  profile_status: ProfileStatus | null;
  organization_attempt?: {operation_id:string; status:OrganizationStatus; reason:string|null} | null;
  profile_summary?:{goods:string|null;logistics:string|null;communication:string|null;tags:string[]};
  profile_updated_at: string | null;
  source_gaps: string[];
};
export type ContactPage = {
  items: Contact[];
  total: number;
  page: number;
  page_size: number;
  role_counts: Record<Role | "all", number>;
};
export type Preferences = {
  daily_time: string;
  daily_enabled: boolean;
  appearance: "system" | "light" | "dark";
  reduce_motion: boolean;
};
export type AppSettings = {
  account_id: string | null;
  run_mode?: "local" | "cloud";
  cloud_user?: CloudUserPublic | null;
  bound_collectors?: CloudCollectorSummary[];
  preferences: Preferences;
  version: number;
  timezone: string;
  source: { state: string };
  model: { state: string; model_id: string | null; connection_state?: string; runtime_ready?:boolean };
  capabilities: { organize: boolean; scheduler: boolean; raw_browser: boolean };
};
export type RoleUpdate = {
  status: string;
  updated: { key: ContactKey; role: Role; role_version: number }[];
  failed: { key: ContactKey; code: string; current_version: number | null }[];
};
export type OperationIssue = {code:string;field_path?:string|null;stage:string;severity:'warning'|'blocker';scope:string;contact_id?:string|null;conversation_id?:string|null;suggested_action:string};
export type OperationReport={version:1;scope_label:string;source_outcome:string;analysis_outcome:string;started_at?:string|null;finished_at?:string|null;contacts:{contact_id:string;name_snapshot?:string|null;analysis_outcome:string;reason:string|null;issues:OperationIssue[]}[];issues:OperationIssue[]};
export type Operation = {
  contact_name_snapshot?:string|null;
  report?:OperationReport|null;
  created_at?:string;
  id: string;
  scope: { account_id: string; contact_id: string | null };
  action: string;
  state:
    | "queued"
    | "running"
    | "stop_requested"
    | "stopped"
    | "succeeded"
    | "failed";
  options?: {text_strategy?: "full" | "relevance" | "agent"; relevance_review_refs?: {message_id:string; revision:number}[] } | null;
  source_state: string | null;
  phase: string;
  counts: Record<string, number>;
  remaining: number;
  error_code: string | null;
  available_actions: string[];
  updated_at: string;
  history_complete: false;
  items?: {
    phase: string;
    state: string;
    error_code: string | null;
    gaps: string[];
  }[];
};
export type TimelineAttachment = {
  id: string;
  state: string;
  mime: string | null;
  reason: string | null;
  downloadable: boolean;
  previewable?: boolean;
  media_kind?: "image" | "file" | "voice" | "video" | "other";
  filename?: string;
};
export type TimelineItem = {
  message_id:string;conversation_id:string;source_title:string|null;source_kind:"private"|"group";
  sender:{contact_id:string|null;display_name:string;role:Role|null;is_self:boolean;identity_state:string;name_status?:string};
  sent_at:string;kind:string;body:string;revision:number;reply_to:string|null;origin:"import"|"archive";
  attachments:TimelineAttachment[];
};
export type SpeechPosition = {current_id:string;index:number;previous_id:string|null;next_id:string|null};
export type SpeechNavigation = {total:number;current_id:string|null;index:number;previous_id:string|null;next_id:string|null;positions?:SpeechPosition[]};
export type TimelinePage = {speech?:SpeechNavigation;previous_cursor?:string|null;items:TimelineItem[];total:number;sources:{conversation_id:string;kind:string;title:string|null}[];next_cursor:string|null;has_more:boolean;timezone:string};
export type ImportPreview = {
  preview_id:string|null;columns:string[];sample_rows:Record<string,string>[];total_rows:number;mapping_defaults:Record<string,string>;
  counts?:{valid:number;rejected:number;new:number;unchanged:number;total:number};
  issues:{row:number;code:string}[];issues_truncated?:boolean;
  sample_messages?:{row:number;sender_id:string|null;conversation_id:string;sent_at:string;body:string;status:string}[];
};
export type ImportResult = {status:string;preview_id:string;already_committed:boolean;counts:{inserted:number;unchanged:number;rejected:number;total:number};issues:{row:number;code:string}[]};

export type V2Stage = "新建联" | "需求沟通" | "报价促单" | "已下单" | "暂缓";
export type V2FollowUpStatus = "todo" | "scheduled" | "normal" | "ordered" | "archived";
export type V2StatusFilter = "todo" | "unconverted" | "ordered" | "archived";
export type V2ScheduleGroupKey = "today" | "campaign" | "tomorrow" | "week" | "later";
export type V2ScheduleGroup = { key: V2ScheduleGroupKey; label: string; items: V2MerchantCard[] };
export type V2SourceWarningLevel = "none" | "offline" | "incompatible" | "account_mismatch";
export type V2SourceLiveStatus = {
  configured: boolean;
  base_url: string;
  reachable: boolean;
  ready: boolean;
  warning_level?: V2SourceWarningLevel;
  cli_version?: string;
  active_account_id?: string;
  active_account_name?: string;
  wechat_installed?: boolean;
  wechat_version?: string;
  wechat_is_app_store?: boolean;
  ffmpeg_available?: boolean;
  bound_account_id: string;
  bound_account_name?: string;
  last_sync_at: string | null;
  message: string;
};
export type V2ContactsPurgeResponse = {
  purged_count: number;
  purged_contact_ids: string[];
  promoted_primary_ids: string[];
};
export type V2PurgedContactItem = {
  contact_id: string;
  masked_id: string;
  purged_at: string;
};
export type V2PurgedContactsResponse = {
  total: number;
  items: V2PurgedContactItem[];
};
export type V2EvidenceSnippet = {
  message_id: string;
  sent_at: string;
  sender_label: string;
  text: string;
  source_contact_id?: string;
};
export type V2CompanyLinkedMember = {
  contact_id: string;
  display_name: string;
  copy_name: string;
  role_label: string;
};
export type V2CompanyCandidate = {
  contact_id: string;
  display_name: string;
  copy_name: string;
  role: Role;
  stage: V2Stage | null;
  shared_group_title: string | null;
  linked_to_primary_id: string | null;
  linked_to_primary_name: string;
};
export type V2MerchantCard = {
  contact_id: string;
  role: Role;
  role_version: number;
  role_locked?: boolean;
  suggested_role: Role;
  role_reason: string;
  display_name: string;
  custom_remark?: string;
  contact_note?: string;
  copy_name: string;
  linked_members?: V2CompanyLinkedMember[];
  stage: V2Stage;
  stage_locked: boolean;
  goods_summary: string;
  route_quote: string;
  blocker: string;
  summary: string;
  evidence_msg_ids: string[];
  evidence_snippets?: V2EvidenceSnippet[];
  manual_note: string;
  tracking_numbers: string;
  next_follow_up_at: string | null;
  next_action: string;
  open_todo_count?: number;
  manual_open_todo_count?: number;
  manual_immediate_todo_count?: number;
  ai_open_todo_count?: number;
  ai_immediate_todo_count?: number;
  suggested_todo_count?: number;
  next_todo_title?: string;
  next_todo_due_date?: string | null;
  demand_entry_count?: number;
  shipment_batch_count?: number;
  unverified_intent_count?: number;
  last_order_date?: string | null;
  last_followed_at: string | null;
  last_message_at: string | null;
  awaiting_reply: boolean;
  silent_hours: number | null;
  follow_up_priority: number;
  follow_up_badge: string;
  follow_up_status?: V2FollowUpStatus;
  in_todo_inbox?: boolean;
  campaign_only_todo?: boolean;
  last_analyzed_at: string | null;
};
export type V2CampaignSummary = {
  wave_id: string | null;
  title: string;
  created_at: string | null;
  days_since_last_wave: number | null;
  cycle_due: boolean;
  open_count: number;
  done_count: number;
  target_count: number;
  default_eligible_count: number;
};
export type V2MerchantList = {
  funnel_counts: Record<V2Stage, number>;
  status_counts?: { pending_confirm?: number; todo: number; scheduled: number; unconverted: number; ordered: number; active: number; archived: number };
  due_count: number;
  campaign_summary?: V2CampaignSummary;
  total: number;
  items: V2MerchantCard[];
};
export type V2FollowUpLog = {
  id: number;
  action_type: "check_in" | "stage_change" | "note";
  stage_before: string;
  stage_after: string;
  note: string;
  next_follow_up_at: string | null;
  created_at: string;
};

export type V2Channel = "海运" | "班列" | "卡航" | "";

export type V2DemandOrderStatus =
  | "ordered"
  | "unverified_intent"
  | "converted"
  | "external"
  | "cancelled";

export type V2DemandFilter = "all" | "ordered" | "unverified_intent" | "closed";

export type V2DemandCategory =
  | "发货批次"
  | "备货意向"
  | "备货计划"
  | "询价报价"
  | "渠道时效"
  | "异常卡点"
  | "合规资质"
  | "发货单号"
  | "其他";

export type V2DemandEntry = {
  entry_id: string;
  contact_id: string;
  event_date: string;
  category: V2DemandCategory;
  summary: string;
  order_no?: string;
  channel?: V2Channel;
  order_status?: V2DemandOrderStatus;
  resolution_note?: string;
  source: "ai" | "manual";
  evidence_msg_ids: string[];
  evidence_snippets: V2EvidenceSnippet[];
  created_at: string;
};

export type V2TodoStatus = "suggested" | "open" | "done" | "dismissed";

export type V2MerchantTodo = {
  todo_id: string;
  contact_id: string;
  title: string;
  due_date: string | null;
  status: V2TodoStatus;
  source: "ai" | "manual";
  evidence_msg_id: string | null;
  evidence_snippet: V2EvidenceSnippet | null;
  completion_note: string;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
};

export type V2AutoPipelineStatus = {
  enabled?: boolean;
  interval_minutes?: number;
  min_interval_minutes?: number;
  manual_cooldown_seconds?: number;
  manual_cooldown_remaining_seconds?: number;
  throttled?: boolean;
  running: boolean;
  phase: string;
  progress_text?: string;
  completed_seq: number;
  last_completed_at: string | null;
  last_note: string;
  last_summary: Record<string, number>;
};

export type V2DirectoryRoleFilter = "all" | "suspected" | Role;

export type V2ContactDirectoryItem = {
  contact_id: string;
  display_name: string;
  custom_remark?: string;
  contact_note?: string;
  copy_name: string;
  primary_contact_id?: string | null;
  primary_display_name?: string;
  company_id?: string | null;
  company_name?: string;
  role: Role;
  role_version: number;
  role_locked: boolean;
  role_source: "manual" | "ai" | "rule" | "unknown";
  role_reason: string;
  stage: V2Stage | null;
  suggested_role: Role;
  suggested_reason: string;
  is_suspected: boolean;
  has_direct_comm: boolean;
  last_activity_at: string | null;
  preview_snippet: string;
  alias_hint?: string;
  search_aliases?: string;
  collector_labels?: string[];
  is_on_my_collector?: boolean;
};

export type V2DirectoryCompanyOption = { company_id: string; company_name: string; stage: V2Stage };

export type V2ContactDirectoryResponse = {
  scope?: "mine" | "region";
  my_collector_bound?: boolean;
  pending_ai_classify_count?: number;
  companies?: V2DirectoryCompanyOption[];
  hidden_silent_count?: number;
  counts: {
    all: number;
    merchant: number;
    provider: number;
    platform: number;
    unknown: number;
    suspected: number;
  };
  total: number;
  items: V2ContactDirectoryItem[];
};

export type V2RoleUpdateResponse = {
  updated_count: number;
  updated_contact_ids: string[];
  role: Role;
  card: V2MerchantCard | null;
  promoted_primary_card?: V2MerchantCard | null;
  company_by_contact?: Record<string, { company_id: string; company_name: string }>;
};

export type V2MessageSnippetQuote = {
  message_id: string;
  sent_at: string;
  day: string;
  sender_name: string;
  source_title: string;
  text: string;
};

export type V2CompanyShop = {
  shop_id: string;
  shop_name: string;
  merchant_entity_id: string;
  route_note: string;
  created_at?: string;
};

export type V2CompanyContact = {
  contact_id: string;
  display_name: string;
  copy_name: string;
  is_primary: boolean;
  created_at?: string;
};

export type V2MergeSuggestionAction =
  | "accept"
  | "split"
  | "dismiss"
  | "mark_platform"
  | "mark_provider"
  | "mark_unknown";

export type V2CompanyMergeSuggestion = {
  contact_id: string;
  display_name: string;
  copy_name: string;
  role?: Role;
  shared_group_title: string;
};

export type V2ShipmentStatus = "intent" | "ordered" | "external" | "cancelled";
export type V2ShipmentChannel =
  | ""
  | "海运"
  | "班列"
  | "卡航"
  | "空派"
  | "美森"
  | "以星"
  | "普船"
  | "海卡";

export type V2CompanyShipment = {
  shipment_id: string;
  company_id: string;
  shop_id: string;
  event_date: string;
  status: V2ShipmentStatus;
  order_no: string;
  provider_name?: string;
  channel: V2ShipmentChannel;
  cargo_summary: string;
  target_warehouse: string;
  quote_note: string;
  evidence_msg_ids: string[];
  evidence_snippet?: V2MessageSnippetQuote | null;
  source: "ai" | "manual";
  created_at: string;
  updated_at: string;
};

export type V2CompanyTodoKind =
  | "icebreak"
  | "reply_inquiry"
  | "chase_provider"
  | "follow_quote"
  | "verify_intent"
  | "campaign"
  | "manual";

export type V2CompanyTodo = {
  todo_id: string;
  company_id: string;
  topic_key?: string;
  contact_id: string | null;
  contact_name: string;
  kind: V2CompanyTodoKind;
  title: string;
  reason: string;
  due_date: string | null;
  status: "open" | "done" | "dismissed";
  source: "ai" | "manual";
  evidence_msg_id: string | null;
  evidence_snippet: V2MessageSnippetQuote | null;
  completion_note: string;
  created_at: string;
  updated_at: string;
  completed_at: string | null;
};

export type V2BlockerType =
  | ""
  | "price"
  | "timeliness"
  | "waiting_cargo"
  | "qualification"
  | "platform_issue"
  | "awaiting_quote"
  | "polite_hold"
  | "other";

export type V2FollowupMode = "active" | "price_card_pool" | "dormant";

export type V2PriceCardPreviewResponse = {
  unconverted_total: number;
  eligible_count: number;
  already_pushed_count?: number;
  refresh_existing_count: number;
  skipped_active_count: number;
  price_card_pool_count: number;
};

export type V2PriceCardPushResponse = {
  pushed_count: number;
  created_count: number;
  refreshed_count: number;
  refresh_existing_count?: number;
  skipped_active_count: number;
  unconverted_total: number;
  today?: string;
};

export type V2TodoFeedItem = V2CompanyTodo & {
  company_name: string;
  company_stage: V2Stage;
  region?: CloudRegion;
  owner_user_id?: string | null;
  owner_display_name?: string;
  lead_source?: string;
  primary_contact_name: string;
  primary_contact_copy?: string;
  blocker_type?: V2BlockerType;
  blocker_label?: string;
  blocker_note?: string;
  followup_mode?: V2FollowupMode;
  bucket: "immediate" | "quoting" | "verify" | "planned";
  is_overdue: boolean;
  is_scheduled?: boolean;
};

export type V2CompanyTodoGroup = {
  company_id: string;
  company_name: string;
  company_stage: V2Stage;
  region?: CloudRegion;
  owner_user_id?: string | null;
  owner_display_name?: string;
  lead_source?: string;
  primary_contact_name: string;
  primary_contact_copy?: string;
  blocker_type?: V2BlockerType;
  blocker_label?: string;
  blocker_note?: string;
  followup_mode?: V2FollowupMode;
  top_bucket: "immediate" | "quoting" | "verify" | "planned";
  is_overdue: boolean;
  is_scheduled: boolean;
  todo_count: number;
  todos: V2TodoFeedItem[];
};

export type V2TodosFeedResponse = {
  today: string;
  total: number;
  scheduled_count?: number;
  price_card_pool_count?: number;
  counts: { immediate: number; quoting: number; verify: number; planned: number };
  items: V2TodoFeedItem[];
  company_groups?: V2CompanyTodoGroup[];
};

export type V2CargoProfile = {
  target_markets: string;
  preferred_channels: string;
  cargo_category: string;
  typical_volume: string;
  latest_quote_summary: string;
};

export type V2LatestCargoProfile = {
  event_date: string;
  status: string;
  target_market: string;
  channel: string;
  cargo_summary: string;
  quote_summary: string;
  is_distinct_from_habitual: boolean;
};

export type MemoryContactRole = {
  contact_id: string;
  name: string;
  role_note: string;
};

export type MemoryProviderPreference = {
  provider_name: string;
  channels: string | string[];
  price_note: string;
  batch_count: number;
  status_note: string;
};

export type MemoryQuoteEntry = {
  route_key: string;
  quote_text: string;
  provider_name?: string;
  volume_hint?: string;
  quoted_at: string;
  status: "valid" | "expired" | "rejected";
};

export type MemoryActiveThread = {
  topic_key: string;
  cargo_summary: string;
  channel: string;
  target_warehouse: string;
  status: string;
  blocker_type: string;
  blocker_note: string;
  next_action_kind: string;
  next_action_title: string;
  next_action_reason: string;
  due_date: string | null;
  evidence_msg_id: string | null;
};

export type MemoryRecentOutcome = {
  closed_at: string;
  topic_key: string;
  outcome: string;
  lesson: string;
};

export type CompanyMemoryDoc = {
  schema_version: number;
  profile: {
    pickup_locations?: string[];
    preferred_providers?: MemoryProviderPreference[];
    contact_roles: MemoryContactRole[];
    cargo_traits: string[];
    operation_constraints: string[];
    target_markets: string;
    preferred_channels: string;
    cargo_category: string;
    typical_volume: string;
  };
  quote_matrix: MemoryQuoteEntry[];
  active_threads: MemoryActiveThread[];
  recent_outcomes: MemoryRecentOutcome[];
  ui_digest: string;
};

export type V2CompanySummary = {
  company_id: string;
  company_name: string;
  region?: CloudRegion;
  owner_user_id?: string | null;
  owner_display_name?: string;
  lead_source?: string;
  memory_doc_version?: number;
  name_confirmed: boolean;
  ai_suggested_name: string;
  name_evidence_msg_id: string | null;
  name_evidence_snippet?: V2MessageSnippetQuote | null;
  primary_contact_id: string | null;
  primary_contact_name: string;
  primary_contact_copy: string;
  contact_count: number;
  shop_count: number;
  shops_preview: V2CompanyShop[];
  stage: V2Stage;
  stage_locked: boolean;
  rolling_memory: string;
  manual_note: string;
  ordered_shipment_count: number;
  intent_shipment_count: number;
  total_shipment_count: number;
  latest_shipment_summary: string;
  cargo_profile?: V2CargoProfile;
  latest_cargo_profile?: V2LatestCargoProfile;
  cargo_profile_summary?: string;
  blocker_type?: V2BlockerType;
  blocker_label?: string;
  blocker_note?: string;
  blocker_locked?: boolean;
  followup_mode?: V2FollowupMode;
  next_review_at?: string | null;
  silence_chase_count?: number;
  pending_agent_trigger?: string;
  open_todo_count: number;
  top_todo_title: string;
  top_todo_due_date: string | null;
  merge_suggestions_count: number;
  search_text?: string;
  last_message_at: string | null;
  last_analyzed_at: string | null;
  updated_at: string;
};

export type V2CompanyListResponse = {
  funnel_counts: Record<V2Stage, number>;
  total: number;
  items: V2CompanySummary[];
};

export type V2CompanyLog = {
  id: number;
  action_type: "check_in" | "stage_change" | "note" | "merge";
  stage_before: string;
  stage_after: string;
  note: string;
  next_follow_up_at: string | null;
  created_at: string;
};

export type V2CompanyBentoDetail = {
  company: V2CompanySummary;
  memory_doc?: CompanyMemoryDoc;
  contacts: V2CompanyContact[];
  merge_suggestions: V2CompanyMergeSuggestion[];
  shops: V2CompanyShop[];
  shipments: V2CompanyShipment[];
  todos: V2CompanyTodo[];
  logs: V2CompanyLog[];
};

export type V2ContactCandidateItem = {
  contact_id: string;
  display_name: string;
  copy_name: string;
  role: Role;
  role_locked?: boolean;
  current_company_name: string;
  shared_group_title?: string;
  alias_hint?: string;
  is_same_group_recommend?: boolean;
};


export type CloudAdminBlacklistItem = {
  entry_id: string;
  target_type: "contact" | "group";
  target_id: string;
  match_name: string;
  resolved_name: string;
  reason: string;
  updated_by?: string;
  updated_at: string;
  pending_resync_count?: number;
  masked: boolean;
  can_remove: boolean;
};

export type CloudAdminBlacklistAccountGroup = {
  account_key: string;
  account_name: string;
  username: string;
  collector_labels: string[];
  is_self: boolean;
  can_remove: boolean;
  item_count: number;
  items: CloudAdminBlacklistItem[];
};

export type CloudAdminBlacklistOverview = {
  policy_version: number;
  global_items: CloudAdminBlacklistItem[];
  account_groups: CloudAdminBlacklistAccountGroup[];
};
