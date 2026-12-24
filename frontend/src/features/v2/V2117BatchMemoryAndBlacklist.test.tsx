import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { request } from "../../api/client";
import type {
  AppSettings,
  V2CompanyBentoDetail,
  V2ContactDirectoryResponse,
} from "../../api/types";
import { SettingsPage } from "../settings/SettingsPage";
import { CompanyBentoRoom } from "./CompanyBentoRoom";
import { V2IdentityDirectoryPage } from "./V2IdentityDirectoryPage";

vi.mock("../../api/client", () => ({
  request: vi.fn(),
  messageFor: (err: unknown) => (err instanceof Error ? err.message : String(err)),
}));

const mockedRequest = vi.mocked(request);

function buildCloudSettings(role: "admin" | "rep", bound = true): AppSettings {
  return {
    account_id: "cloud_shared",
    run_mode: "cloud",
    version: 1,
    timezone: "Asia/Shanghai",
    source: { state: "not_checked" },
    capabilities: { organize: true, scheduler: false, raw_browser: true },
    cloud_user: {
      user_id: role === "admin" ? "u_admin" : "u_rep",
      username: role === "admin" ? "admin" : "rep_wang",
      display_name: role === "admin" ? "管理员老周" : "王销售",
      role,
      allowed_regions: ["eu", "us"],
      active: true,
    },
    bound_collectors: bound
      ? [
          {
            collector_wxid: role === "admin" ? "wxid_col_admin" : "wxid_col_wang",
            display_name: role === "admin" ? "老周工作号" : "小王工作号",
            default_region: "eu",
            status: "online",
            wechat_version: "4.2.1",
            last_heartbeat_at: "2026-12-23T06:00:00Z",
            last_push_at: "2026-12-23T06:00:00Z",
            pushed_today_count: 50,
            last_error: "",
          },
        ]
      : [],
    preferences: {
      daily_time: "09:00",
      daily_enabled: false,
      appearance: "light",
      reduce_motion: true,
    },
    model: {
      state: "configured",
      model_id: "deepseek-flash",
      runtime_ready: true,
    },
  };
}

describe("v2.1.17 Batch-Driven Memory, Contact AI Classify & Grouped Blacklist UI", () => {
  beforeEach(() => {
    mockedRequest.mockReset();
  });

  it("renders 服务商 column & modal field in CompanyBentoRoom and 5-section MemoryLedgerDrawer", async () => {
    const user = userEvent.setup();
    let createdShipmentBody: Record<string, unknown> | null = null;

    const detailFixture: V2CompanyBentoDetail = {
      company: {
        company_id: "cmp_huayao",
        company_name: "深圳市华耀光电有限公司",
        region: "eu",
        name_confirmed: true,
        ai_suggested_name: "",
        name_evidence_msg_id: null,
        primary_contact_id: "c_chen",
        primary_contact_name: "陈总",
        primary_contact_copy: "陈总",
        contact_count: 1,
        shop_count: 0,
        shops_preview: [],
        stage: "已下单",
        stage_locked: false,
        rolling_memory: "【最新动态】德国DTM2 520KG户外壁灯已走云途卡航",
        manual_note: "",
        ordered_shipment_count: 1,
        intent_shipment_count: 1,
        total_shipment_count: 2,
        latest_shipment_summary: "2026-10-12 · 云途货运 · 卡航 · 520KG户外壁灯",
        cargo_profile: {
          target_markets: "德国 / 波兰",
          preferred_channels: "卡航 / 海运",
          cargo_category: "户外照明灯具",
          typical_volume: "500-800KG/票",
          latest_quote_summary: "14.5/kg包税",
        },
        open_todo_count: 0,
        top_todo_title: "",
        top_todo_due_date: null,
        merge_suggestions_count: 0,
        last_message_at: "2026-10-12T09:00:00Z",
        last_analyzed_at: "2026-10-12T09:05:00Z",
        updated_at: "2026-10-12T09:05:00Z",
      },
      memory_doc: {
        schema_version: 3,
        profile: {
          pickup_locations: ["东莞塘厦林村工业区16号 陈厂长 13800138000"],
          contact_roles: [],
          cargo_traits: ["内置锂电有MSDS"],
          operation_constraints: ["一般贸易报关退税"],
          target_markets: "德国 / 波兰",
          preferred_channels: "卡航 / 海运",
          cargo_category: "户外照明灯具",
          typical_volume: "500-800KG/票",
          preferred_providers: [
            {
              provider_name: "云途货运",
              channels: "卡航 / 班列",
              price_note: "14.5/kg包税",
              batch_count: 2,
              status_note: "已走承运 2 票",
            },
          ],
        },
        quote_matrix: [
          {
            route_key: "德国DTM2:卡航",
            quote_text: "14.5/kg包税",
            provider_name: "云途货运",
            volume_hint: "520KG",
            quoted_at: "2026-10-12",
            status: "valid",
          },
          {
            route_key: "德国DTM2:卡航",
            quote_text: "14.2/kg包税",
            provider_name: "九方通逊",
            volume_hint: "500KG",
            quoted_at: "2026-10-11",
            status: "valid",
          },
        ],
        active_threads: [],
        recent_outcomes: [],
        ui_digest: "",
      },
      contacts: [
        {
          contact_id: "c_chen",
          display_name: "陈总",
          copy_name: "陈总",
          is_primary: true,
        },
      ],
      merge_suggestions: [],
      shops: [],
      shipments: [
        {
          shipment_id: "sh_01",
          company_id: "cmp_huayao",
          shop_id: "",
          event_date: "2026-10-12",
          status: "ordered",
          order_no: "EU-FH2610120088",
          provider_name: "云途货运",
          channel: "卡航",
          cargo_summary: "45箱 520KG户外壁灯",
          target_warehouse: "德国DTM2",
          quote_note: "14.5/kg包税",
          evidence_msg_ids: [],
          source: "ai",
          created_at: "2026-10-12T09:00:00Z",
          updated_at: "2026-10-12T09:00:00Z",
        },
      ],
      todos: [],
      logs: [],
    };

    mockedRequest.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/companies/cmp_huayao") && (!init?.method || init.method === "GET")) {
        return detailFixture;
      }
      if (url === "/api/v2/companies/cmp_huayao/shipments" && init?.method === "POST") {
        createdShipmentBody = JSON.parse(String(init.body));
        return { shipment_id: "sh_02" };
      }
      return {};
    });

    render(
      <CompanyBentoRoom
        settings={buildCloudSettings("admin", true)}
        companyId="cmp_huayao"
        revision={1}
        onBack={() => {}}
        onNavigateCompany={() => {}}
        onCompanyDeleted={() => {}}
        onOpenChat={() => {}}
        notify={() => {}}
      />,
    );

    const shSection = await screen.findByLabelText("公司备货记录");
    expect(within(shSection).getByRole("columnheader", { name: "服务商" })).toBeTruthy();
    expect(within(shSection).getByText("云途货运")).toBeTruthy();

    // Create shipment modal submits provider_name
    await user.click(within(shSection).getByRole("button", { name: /新增备货/ }));
    const createDialog = await screen.findByRole("dialog", { name: "新增备货记录" });
    await user.type(within(createDialog).getByPlaceholderText(/货量与品名摘要/), "30箱草坪灯 380KG");
    await user.type(within(createDialog).getByPlaceholderText(/服务商/), "九方通逊");
    await user.click(within(createDialog).getByRole("button", { name: "保存备货" }));

    await waitFor(() => {
      expect(createdShipmentBody).toMatchObject({
        cargo_summary: "30箱草坪灯 380KG",
        provider_name: "九方通逊",
      });
    });

    // Open MemoryLedgerDrawer and verify the 5 high-value sections
    await user.click(screen.getByRole("button", { name: /记忆账本/ }));
    const drawer = await screen.findByRole("dialog", { name: /记忆账本/ });
    expect(within(drawer).getByLabelText("常备货品与货量规律")).toBeTruthy();
    const provSec = within(drawer).getByLabelText("合作与报价服务商记录");
    expect(within(provSec).getByText("云途货运")).toBeTruthy();
    expect(within(provSec).getByText("卡航")).toBeTruthy();
    expect(within(provSec).getByText("班列")).toBeTruthy();
    expect(within(provSec).getByText("已走承运 2 票").className).toContain("green");
    await user.click(within(drawer).getByRole("button", { name: /复制账本摘要/ }));
    const quoteSec = within(drawer).getByLabelText("曾走渠道与分航线价格底账");
    expect(within(quoteSec).getByText(/520KG/)).toBeTruthy();
    expect(within(quoteSec).getByText("九方通逊")).toBeTruthy();
    expect(within(drawer).getByLabelText("常用提货信息")).toBeTruthy();
    expect(within(drawer).getByLabelText("报关与作业硬约束")).toBeTruthy();
  });

  it("supports AI 识别未定身份 button, 疑似非商家 tab, rep colleague-contact disablement, and admin personal/global purge scope selector", async () => {
    const user = userEvent.setup();
    let classifyAutoCalled = false;
    const purgeBodies: Array<Record<string, unknown>> = [];

    const dirFixture: V2ContactDirectoryResponse = {
      scope: "region",
      my_collector_bound: true,
      pending_ai_classify_count: 5,
      hidden_silent_count: 0,
      counts: { all: 2, merchant: 1, provider: 0, platform: 0, unknown: 1, suspected: 1 },
      total: 2,
      items: [
        {
          contact_id: "c_colleague_only",
          display_name: "同事侧联系人阿凯",
          copy_name: "阿凯",
          role: "merchant",
          role_version: 1,
          role_locked: false,
          role_source: "ai",
          role_reason: "",
          stage: "新建联",
          suggested_role: "provider",
          suggested_reason: "备注含云途货运",
          is_suspected: true,
          is_on_my_collector: false,
          has_direct_comm: true,
          last_activity_at: "2026-12-22T10:00:00Z",
          preview_snippet: "德国卡航14.5/kg收货",
        },
        {
          contact_id: "c_my_friend",
          display_name: "本人微信老同学",
          copy_name: "老同学",
          role: "unknown",
          role_version: 1,
          role_locked: false,
          role_source: "unknown",
          role_reason: "",
          stage: null,
          suggested_role: "unknown",
          suggested_reason: "",
          is_suspected: false,
          is_on_my_collector: true,
          has_direct_comm: true,
          last_activity_at: "2026-12-22T09:00:00Z",
          preview_snippet: "周末出来吃饭",
        },
      ],
    };

    mockedRequest.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/v2/contacts/directory")) return dirFixture;
      if (url === "/api/v2/contacts/classify-auto" && init?.method === "POST") {
        classifyAutoCalled = true;
        return { classified: 3, remaining: 2 };
      }
      if (url === "/api/v2/contacts/purge" && init?.method === "POST") {
        const b = JSON.parse(String(init.body));
        purgeBodies.push(b);
        return {
          purged_count: b.contact_ids.length,
          purged_contact_ids: b.contact_ids,
          promoted_primary_ids: [],
          applied_scope: b.purge_scope === "global" ? "global" : "personal",
        };
      }
      return { items: [], messages: [] };
    });

    // 1) Rep view: AI classify button works, 疑似非商家 tab visible, colleague-only contact's 永久移除 is disabled!
    const { unmount } = render(
      <V2IdentityDirectoryPage
        settings={buildCloudSettings("rep", true)}
        revision={1}
        onRoleChanged={() => {}}
        onOpenInWorkspace={() => {}}
        notify={() => {}}
      />,
    );

    expect(await screen.findByRole("tab", { name: /疑似非商家/ })).toBeTruthy();
    const aiBtn = screen.getByRole("button", { name: /AI 识别未定身份/ });
    await user.click(aiBtn);
    await waitFor(() => expect(classifyAutoCalled).toBe(true));

    // Colleague-only contact is selected first -> 永久移除 disabled for rep
    const inspectorPurgeBtn = screen.getByRole("button", { name: "永久移除" });
    expect((inspectorPurgeBtn as HTMLButtonElement).disabled).toBe(true);
    unmount();

    // 2) Bound Admin view: selecting own-collector contact opens modal with personal/global radio (defaults to personal, can switch to global)
    render(
      <V2IdentityDirectoryPage
        settings={buildCloudSettings("admin", true)}
        revision={1}
        onRoleChanged={() => {}}
        onOpenInWorkspace={() => {}}
        notify={() => {}}
      />,
    );

    const ownRow = await screen.findByText("本人微信老同学");
    await user.click(ownRow);
    const admPurgeBtn = screen.getByRole("button", { name: "永久移除" });
    expect((admPurgeBtn as HTMLButtonElement).disabled).toBe(false);
    await user.click(admPurgeBtn);

    const purgeDialog = await screen.findByRole("dialog", { name: "确认永久移除联系人" });
    const personalRadio = within(purgeDialog).getByRole("radio", { name: /仅从我本人微信移除/ }) as HTMLInputElement;
    const globalRadio = within(purgeDialog).getByRole("radio", { name: /全局永久移除/ }) as HTMLInputElement;
    expect(personalRadio.checked).toBe(true);

    await user.click(globalRadio);
    await user.type(within(purgeDialog).getByLabelText("永久移除确认口令"), "确认永久移除");
    await user.click(within(purgeDialog).getByRole("button", { name: "确认永久移除" }));

    await waitFor(() => {
      expect(purgeBodies[0]).toMatchObject({
        contact_ids: ["c_my_friend"],
        purge_scope: "global",
      });
    });
  });

  it("removes blacklist search box in SettingsPage: rep manages own entries while admin sees global + per-account masked read-only groups", async () => {
    const user = userEvent.setup();
    const deletedUrls: string[] = [];

    mockedRequest.mockImplementation(async (url: string, init?: RequestInit) => {
      if (url === "/api/cloud/me/collector-onboarding") {
        return {
          bind_token: "bind_123",
          server_origin: "http://127.0.0.1:8768",
          install_command: "curl -fsS http://127.0.0.1:8768/install.sh | bash",
          command_download_url: "/api/collector/v1/install.command?token=bind_123",
          collectors: [],
        };
      }
      if (url === "/api/cloud/me/blacklist" && (!init?.method || init.method === "GET")) {
        return {
          policy_version: 2,
          items: [
            {
              entry_id: "bl_rep_own_1",
              target_type: "contact",
              target_id: "wxid_rep_friend",
              match_name: "发小阿强",
              resolved_name: "发小阿强",
              reason: "self_directory_purge",
            },
          ],
        };
      }
      if (url === "/api/cloud/admin/blacklist/overview") {
        return {
          policy_version: 5,
          global_items: [
            {
              entry_id: "bl_global_1",
              target_type: "contact",
              target_id: "wxid_spam_01",
              match_name: "违规广告号",
              resolved_name: "违规广告号",
              reason: "directory_permanent_purge",
              updated_by: "管理员老周",
              updated_at: "2026-12-23T05:00:00Z",
              pending_resync_count: 0,
              masked: false,
              can_remove: true,
            },
          ],
          account_groups: [
            {
              account_key: "user:u_admin",
              account_name: "管理员老周",
              username: "admin",
              collector_labels: ["老周工作号"],
              is_self: true,
              can_remove: true,
              item_count: 1,
              items: [
                {
                  entry_id: "bl_adm_self_1",
                  target_type: "contact",
                  target_id: "wxid_adm_pal",
                  match_name: "老周球友",
                  resolved_name: "老周球友",
                  reason: "self_directory_purge",
                  updated_at: "2026-12-23T04:00:00Z",
                  masked: false,
                  can_remove: true,
                },
              ],
            },
            {
              account_key: "user:u_wang",
              account_name: "王销售",
              username: "rep_wang",
              collector_labels: ["小王工作号"],
              is_self: false,
              can_remove: false,
              item_count: 1,
              items: [
                {
                  entry_id: "bl_wang_priv_1",
                  target_type: "contact",
                  target_id: "wxid_wi***88",
                  match_name: "老**",
                  resolved_name: "老**",
                  reason: "personal_privacy",
                  updated_at: "2026-12-23T03:00:00Z",
                  masked: true,
                  can_remove: false,
                },
              ],
            },
          ],
        };
      }
      if (init?.method === "DELETE") {
        deletedUrls.push(url);
        return { ok: true };
      }
      return {};
    });

    // 1) Rep Settings: no search box, shows 我的同步黑名单, allows restoring own entry
    const { unmount } = render(
      <SettingsPage settings={buildCloudSettings("rep", true)} saving={false} onSave={async () => {}} />,
    );
    const repCard = await screen.findByLabelText("我的同步黑名单");
    expect(screen.queryByLabelText("搜索黑名单联系人或群聊")).toBeNull();
    expect(screen.queryByRole("button", { name: /添加黑名单/ })).toBeNull();
    expect(within(repCard).getByText("发小阿强")).toBeTruthy();
    await user.click(within(repCard).getByRole("button", { name: "移出黑名单 bl_rep_own_1" }));
    await waitFor(() => expect(deletedUrls).toContain("/api/cloud/me/blacklist/bl_rep_own_1"));
    unmount();

    // 2) Admin Settings: no search box, shows 全局同步黑名单管理 with global + per-account sections
    render(
      <SettingsPage settings={buildCloudSettings("admin", true)} saving={false} onSave={async () => {}} />,
    );
    const admCard = await screen.findByLabelText("全局同步黑名单管理");
    expect(screen.queryByLabelText("搜索黑名单联系人或群聊")).toBeNull();

    const globalSec = within(admCard).getByLabelText("全局黑名单");
    expect(within(globalSec).getByText("违规广告号")).toBeTruthy();
    await user.click(within(globalSec).getByRole("button", { name: "移出黑名单 bl_global_1" }));
    await waitFor(() => expect(deletedUrls).toContain("/api/cloud/admin/blacklist/bl_global_1"));

    const selfSec = within(admCard).getByLabelText("账号黑名单 管理员老周");
    expect(within(selfSec).getByText("老周球友")).toBeTruthy();
    expect(within(selfSec).getByRole("button", { name: "移出黑名单 bl_adm_self_1" })).toBeTruthy();

    const wangSec = within(admCard).getByLabelText("账号黑名单 王销售");
    expect(within(wangSec).getByText("老**")).toBeTruthy();
    expect(within(wangSec).getByText("wxid_wi***88")).toBeTruthy();
    expect(within(wangSec).getByText(/不可恢复/)).toBeTruthy();
    expect(within(wangSec).queryByRole("button", { name: /移出/ })).toBeNull();
  });
});
