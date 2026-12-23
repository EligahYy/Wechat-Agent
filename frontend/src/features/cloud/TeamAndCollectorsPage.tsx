import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  Cpu,
  Eye,
  EyeOff,
  KeyRound,
  Pause,
  Pencil,
  Play,
  Radio,
  RefreshCw,
  Shield,
  Trash2,
  UserPlus,
  Users,
} from "lucide-react";
import { messageFor, request } from "../../api/client";
import type { AppSettings, CloudRegion, CloudUserPublic, V2AutoPipelineStatus } from "../../api/types";
import { Dialog } from "../../components/Dialog";
import { ModelConfigDialog } from "../settings/ModelConfigDialog";
import { ModelConnectionStatus } from "../settings/ModelConnectionStatus";
import { formatBeijingShortTime } from "../v2/beijingTime";

type AdminCollectorItem = {
  collector_wxid: string;
  display_name: string;
  owner_user_id: string | null;
  owner_display_name: string;
  default_region: CloudRegion;
  token_hint?: string;
  enabled: number | boolean;
  status: string;
  wechat_version?: string;
  last_heartbeat_at: string | null;
  last_push_at: string | null;
  pushed_today_count: number;
  last_error?: string;
};


const CLOUD_AUTO_ORGANIZE_INTERVALS: Array<{ value: number; label: string }> = [
  { value: 30, label: "30分钟" },
  { value: 60, label: "60分钟" },
  { value: 120, label: "2小时" },
  { value: 240, label: "4小时" },
  { value: 480, label: "8小时" },
  { value: 720, label: "12小时" },
  { value: 1440, label: "每天" },
];

function formatRegionLabel(reg: CloudRegion): string {
  return reg === "us" ? "美区 (GLO)" : "欧区 (EU)";
}

export function TeamAndCollectorsPage({
  settings,
  autoEnabled = true,
  autoRunning = false,
  onAutoConfigChanged,
  onManualOrganize,
  onUsersChanged,
  onModelChanged,
  notify,
}: {
  settings: AppSettings;
  autoEnabled?: boolean;
  autoRunning?: boolean;
  onAutoConfigChanged?: (snap: V2AutoPipelineStatus) => void;
  onManualOrganize?: () => void;
  onUsersChanged?: () => void;
  onModelChanged?: () => void;
  notify: (msg: string) => void;
}) {
  const [users, setUsers] = useState<CloudUserPublic[]>([]);
  const [collectors, setCollectors] = useState<AdminCollectorItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);

  // Create user modal state
  const [createModalOpen, setCreateModalOpen] = useState(false);
  const [newUsername, setNewUsername] = useState("");
  const [newDisplayName, setNewDisplayName] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [showNewPwd, setShowNewPwd] = useState(false);
  const [newRole, setNewRole] = useState<"rep" | "admin">("rep");
  const [newRegions, setNewRegions] = useState<CloudRegion[]>(["eu"]);

  // Edit user permissions modal state
  const [editTarget, setEditTarget] = useState<CloudUserPublic | null>(null);
  const [editDisplayName, setEditDisplayName] = useState("");
  const [editRole, setEditRole] = useState<"rep" | "admin">("rep");
  const [editRegions, setEditRegions] = useState<CloudRegion[]>(["eu"]);

  // Reset user password modal state
  const [resetPwdTarget, setResetPwdTarget] = useState<CloudUserPublic | null>(null);
  const [resetPwdValue, setResetPwdValue] = useState("");
  const [showResetPwd, setShowResetPwd] = useState(false);

  // Delete user confirmation modal state
  const [deleteTarget, setDeleteTarget] = useState<CloudUserPublic | null>(null);

  // Cloud AI Model dialog & Auto-Organize schedule state
  const [modelOpen, setModelOpen] = useState(false);
  const [orgEnabled, setOrgEnabled] = useState<boolean>(autoEnabled);
  const [orgIntervalMinutes, setOrgIntervalMinutes] = useState<number>(60);
  const [orgSaving, setOrgSaving] = useState(false);

  useEffect(() => {
    setOrgEnabled(autoEnabled);
  }, [autoEnabled]);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const accId = settings.account_id || "cloud_shared";
      const [uRes, cRes, autoSnap] = await Promise.all([
        request<{ items: CloudUserPublic[] }>("/api/cloud/admin/users"),
        request<{ items: AdminCollectorItem[] }>("/api/cloud/admin/collectors"),
        request<V2AutoPipelineStatus>(
          `/api/v2/pipeline/auto-status?${new URLSearchParams({ account_id: accId })}`,
        ).catch(() => null),
      ]);
      setUsers(Array.isArray(uRes?.items) ? uRes.items : []);
      setCollectors(Array.isArray(cRes?.items) ? cRes.items : []);
      if (autoSnap && typeof autoSnap.enabled === "boolean") {
        setOrgEnabled(autoSnap.enabled);
        if (typeof autoSnap.interval_minutes === "number" && autoSnap.interval_minutes >= 5) {
          setOrgIntervalMinutes(autoSnap.interval_minutes);
        }
      }
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setLoading(false);
    }
  }, [notify, settings.account_id]);

  const handleUpdateAutoOrganize = async (patch: {
    enabled?: boolean;
    interval_minutes?: number;
  }) => {
    if (orgSaving) return;
    setOrgSaving(true);
    try {
      const accId = settings.account_id || "cloud_shared";
      const snap = await request<V2AutoPipelineStatus>("/api/v2/pipeline/auto-config", {
        method: "POST",
        body: JSON.stringify({
          account_id: accId,
          ...patch,
        }),
      });
      if (typeof snap.enabled === "boolean") {
        setOrgEnabled(snap.enabled);
      }
      if (typeof snap.interval_minutes === "number") {
        setOrgIntervalMinutes(snap.interval_minutes);
      }
      onAutoConfigChanged?.(snap);
      if (patch.interval_minutes !== undefined) {
        const matched = CLOUD_AUTO_ORGANIZE_INTERVALS.find((o) => o.value === patch.interval_minutes);
        notify(`已将 AI 自动整理间隔设为 ${matched ? matched.label : `${patch.interval_minutes} 分钟`}`);
      } else if (patch.enabled !== undefined) {
        notify(patch.enabled ? "已开启云端 AI 自动整理" : "已暂停云端 AI 自动整理");
      }
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setOrgSaving(false);
    }
  };

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const openCreateModal = () => {
    setNewUsername("");
    setNewDisplayName("");
    setNewPassword("");
    setShowNewPwd(false);
    setNewRole("rep");
    setNewRegions(["eu"]);
    setCreateModalOpen(true);
  };

  const handleCreateUser = async (ev: FormEvent) => {
    ev.preventDefault();
    if (!newUsername.trim() || newPassword.length < 6 || busy) return;
    setBusy(true);
    try {
      const regionsPayload: CloudRegion[] =
        newRole === "admin" ? ["eu", "us"] : newRegions.length > 0 ? newRegions : ["eu"];
      await request("/api/cloud/admin/users", {
        method: "POST",
        body: JSON.stringify({
          username: newUsername.trim(),
          display_name: newDisplayName.trim() || newUsername.trim(),
          password: newPassword,
          role: newRole,
          allowed_regions: regionsPayload,
        }),
      });
      setCreateModalOpen(false);
      await loadAll();
      onUsersChanged?.();
      notify("已创建成员账号（同事登录后可一键复制终端命令完成工作微信绑定）");
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBusy(false);
    }
  };

  const openEditModal = (u: CloudUserPublic) => {
    setEditTarget(u);
    setEditDisplayName(u.display_name);
    setEditRole(u.role);
    setEditRegions(u.allowed_regions.length > 0 ? [...u.allowed_regions] : ["eu"]);
  };

  const handleSavePermissions = async (ev: FormEvent) => {
    ev.preventDefault();
    if (!editTarget || busy) return;
    setBusy(true);
    try {
      const regionsPayload: CloudRegion[] =
        editRole === "admin" ? ["eu", "us"] : editRegions.length > 0 ? editRegions : ["eu"];
      await request(`/api/cloud/admin/users/${encodeURIComponent(editTarget.user_id)}`, {
        method: "PATCH",
        body: JSON.stringify({
          display_name: editDisplayName.trim() || editTarget.display_name,
          role: editRole,
          allowed_regions: regionsPayload,
        }),
      });
      setEditTarget(null);
      await loadAll();
      onUsersChanged?.();
      notify(`已更新 ${editTarget.display_name} 的角色与可访问区域权限`);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBusy(false);
    }
  };

  const openResetPwdModal = (u: CloudUserPublic) => {
    setResetPwdTarget(u);
    setResetPwdValue("");
    setShowResetPwd(false);
  };

  const handleConfirmResetPwd = async (ev: FormEvent) => {
    ev.preventDefault();
    if (!resetPwdTarget || resetPwdValue.length < 6 || busy) return;
    setBusy(true);
    try {
      await request(`/api/cloud/admin/users/${encodeURIComponent(resetPwdTarget.user_id)}`, {
        method: "PATCH",
        body: JSON.stringify({ reset_password: resetPwdValue }),
      });
      const targetName = resetPwdTarget.display_name;
      setResetPwdTarget(null);
      setResetPwdValue("");
      await loadAll();
      notify(`已重置 ${targetName} 的登录密码（该账号旧登录会话已下线）`);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBusy(false);
    }
  };

  const handleToggleUserActive = async (u: CloudUserPublic) => {
    if (busy) return;
    setBusy(true);
    try {
      await request(`/api/cloud/admin/users/${encodeURIComponent(u.user_id)}`, {
        method: "PATCH",
        body: JSON.stringify({ active: !u.active }),
      });
      await loadAll();
      onUsersChanged?.();
      notify(u.active ? `已停用账号 ${u.display_name}` : `已恢复启用账号 ${u.display_name}`);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmDeleteUser = async () => {
    if (!deleteTarget || busy) return;
    setBusy(true);
    try {
      await request(`/api/cloud/admin/users/${encodeURIComponent(deleteTarget.user_id)}`, {
        method: "DELETE",
      });
      const deletedName = deleteTarget.display_name;
      setDeleteTarget(null);
      await loadAll();
      onUsersChanged?.();
      notify(`已删除成员账号 ${deletedName}`);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBusy(false);
    }
  };

  const handleForceUnbindCollector = async (wxid: string) => {
    if (busy) return;
    setBusy(true);
    try {
      await request(`/api/cloud/admin/collectors/${encodeURIComponent(wxid)}`, {
        method: "DELETE",
      });
      await loadAll();
      onUsersChanged?.();
      notify(`已解绑 ${wxid} 并清理其上云私聊与孤立记录`);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBusy(false);
    }
  };

  const handleTriggerResync180d = async (wxid: string) => {
    if (busy) return;
    setBusy(true);
    try {
      await request(`/api/cloud/admin/collectors/${encodeURIComponent(wxid)}/resync-history`, {
        method: "POST",
      });
      notify(`已下发全量聊天记录补拉指令（${wxid} 将在下次心跳自动全量同步）`);
    } catch (err) {
      notify(messageFor(err));
    } finally {
      setBusy(false);
    }
  };

  const modelConfigured = settings.model?.state === "configured" && Boolean(settings.model?.model_id);
  const currentUserId = settings.cloud_user?.user_id || "";

  return (
    <section className="bento-overview-page cloud-admin-page" aria-label="应用后台管理中心">
      {modelOpen && settings.account_id && (
        <ModelConfigDialog
          accountId={settings.account_id}
          onClose={() => setModelOpen(false)}
          onChanged={() => onModelChanged?.()}
        />
      )}

      {/* 弹窗 1：创建成员账号 */}
      {createModalOpen && (
      <Dialog
        open
        title="创建成员账号"
        onClose={() => !busy && setCreateModalOpen(false)}
        footer={
          <div className="cloud-modal-footer-actions">
            <button
              type="button"
              className="bento-btn ghost sm"
              disabled={busy}
              onClick={() => setCreateModalOpen(false)}
            >
              取消
            </button>
            <button
              type="submit"
              form="cloud-create-user-form"
              className="bento-btn primary sm"
              disabled={!newUsername.trim() || newPassword.length < 6 || busy}
            >
              确认创建账号
            </button>
          </div>
        }
      >
        <form
          id="cloud-create-user-form"
          className="cloud-modal-form"
          onSubmit={(ev) => void handleCreateUser(ev)}
        >
          <label className="cloud-form-field">
            <span>登录账号</span>
            <input
              type="text"
              autoFocus
              value={newUsername}
              onChange={(e) => setNewUsername(e.target.value)}
              placeholder="如 eu_zhang / us_lily"
              aria-label="新成员登录账号"
            />
          </label>
          <label className="cloud-form-field">
            <span>显示姓名</span>
            <input
              type="text"
              value={newDisplayName}
              onChange={(e) => setNewDisplayName(e.target.value)}
              placeholder="如 欧区小张 / 美区小李"
              aria-label="新成员姓名"
            />
          </label>
          <label className="cloud-form-field">
            <span>初始密码（至少 6 位）</span>
            <div className="cloud-pwd-input-wrap">
              <input
                type={showNewPwd ? "text" : "password"}
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                placeholder="请输入至少 6 位初始密码"
                aria-label="新成员初始密码"
              />
              <button
                type="button"
                className="cloud-pwd-eye-btn"
                aria-label={showNewPwd ? "隐藏初始密码" : "显示初始密码"}
                onClick={() => setShowNewPwd((v) => !v)}
              >
                {showNewPwd ? <EyeOff size={15} /> : <Eye size={15} />}
              </button>
            </div>
          </label>
          <div className="cloud-form-field">
            <span>账号角色</span>
            <div className="cloud-check-group" role="radiogroup" aria-label="新成员角色">
              <label className={`cloud-check-pill${newRole === "rep" ? " is-checked" : ""}`}>
                <input
                  type="radio"
                  name="create_user_role"
                  checked={newRole === "rep"}
                  onChange={() => setNewRole("rep")}
                />
                <span>业务员</span>
              </label>
              <label className={`cloud-check-pill${newRole === "admin" ? " is-checked" : ""}`}>
                <input
                  type="radio"
                  name="create_user_role"
                  checked={newRole === "admin"}
                  onChange={() => {
                    setNewRole("admin");
                    setNewRegions(["eu", "us"]);
                  }}
                />
                <span>管理员</span>
              </label>
            </div>
          </div>
          <div className="cloud-form-field">
            <span>可访问区域（可多选）</span>
            <div className="cloud-check-group" role="group" aria-label="新成员授权大区">
              {(["eu", "us"] as const).map((reg) => {
                const checked = newRole === "admin" ? true : newRegions.includes(reg);
                const labelTxt = reg === "eu" ? "欧区 (EU)" : "美区 (GLO)";
                return (
                  <label
                    key={reg}
                    className={`cloud-check-pill${checked ? " is-checked" : ""}${newRole === "admin" ? " is-disabled" : ""}`}
                  >
                    <input
                      type="checkbox"
                      checked={checked}
                      disabled={newRole === "admin"}
                      onChange={() =>
                        setNewRegions((prev) =>
                          prev.includes(reg)
                            ? prev.length > 1
                              ? prev.filter((x) => x !== reg)
                              : prev
                            : [...prev, reg],
                        )
                      }
                    />
                    <span>{labelTxt}</span>
                  </label>
                );
              })}
            </div>
          </div>
        </form>
      </Dialog>
      )}

      {/* 弹窗 2：编辑权限（角色与可访问区域） */}
      {editTarget && (
      <Dialog
        open
        title={editTarget ? `编辑账号权限 · @${editTarget.username}` : "编辑账号权限"}
        onClose={() => !busy && setEditTarget(null)}
        footer={
          <div className="cloud-modal-footer-actions">
            <button
              type="button"
              className="bento-btn ghost sm"
              disabled={busy}
              onClick={() => setEditTarget(null)}
            >
              取消
            </button>
            <button
              type="submit"
              form="cloud-edit-user-form"
              className="bento-btn primary sm"
              disabled={busy}
            >
              保存权限修改
            </button>
          </div>
        }
      >
        {editTarget && (
          <form
            id="cloud-edit-user-form"
            className="cloud-modal-form"
            onSubmit={(ev) => void handleSavePermissions(ev)}
          >
            <label className="cloud-form-field">
              <span>显示姓名</span>
              <input
                type="text"
                value={editDisplayName}
                onChange={(e) => setEditDisplayName(e.target.value)}
                aria-label="编辑成员姓名"
              />
            </label>
            <div className="cloud-form-field">
              <span>账号角色</span>
              <div className="cloud-check-group" role="radiogroup" aria-label="编辑成员角色">
                <label
                  className={`cloud-check-pill${editRole === "rep" ? " is-checked" : ""}${editTarget.user_id === currentUserId ? " is-disabled" : ""}`}
                >
                  <input
                    type="radio"
                    name="edit_user_role"
                    disabled={editTarget.user_id === currentUserId}
                    checked={editRole === "rep"}
                    onChange={() => setEditRole("rep")}
                  />
                  <span>业务员</span>
                </label>
                <label className={`cloud-check-pill${editRole === "admin" ? " is-checked" : ""}`}>
                  <input
                    type="radio"
                    name="edit_user_role"
                    checked={editRole === "admin"}
                    onChange={() => {
                      setEditRole("admin");
                      setEditRegions(["eu", "us"]);
                    }}
                  />
                  <span>管理员</span>
                </label>
              </div>
            </div>
            <div className="cloud-form-field">
              <span>可访问区域（可多选）</span>
              <div className="cloud-check-group" role="group" aria-label="编辑可访问区域">
                {(["eu", "us"] as const).map((reg) => {
                  const checked = editRole === "admin" ? true : editRegions.includes(reg);
                  const regLabel = formatRegionLabel(reg);
                  return (
                    <label
                      key={reg}
                      className={`cloud-check-pill${checked ? " is-checked" : ""}${editRole === "admin" ? " is-disabled" : ""}`}
                    >
                      <input
                        type="checkbox"
                        aria-label={`授权区域 ${regLabel}`}
                        checked={checked}
                        disabled={editRole === "admin"}
                        onChange={() =>
                          setEditRegions((prev) =>
                            prev.includes(reg)
                              ? prev.length > 1
                                ? prev.filter((x) => x !== reg)
                                : prev
                              : [...prev, reg],
                          )
                        }
                      />
                      <span>{regLabel}</span>
                    </label>
                  );
                })}
              </div>
            </div>
          </form>
        )}
      </Dialog>
      )}

      {/* 弹窗 3：重置成员密码 */}
      {resetPwdTarget && (
      <Dialog
        open
        title={resetPwdTarget ? `重置登录密码 · ${resetPwdTarget.display_name}` : "重置登录密码"}
        onClose={() => !busy && setResetPwdTarget(null)}
        footer={
          <div className="cloud-modal-footer-actions">
            <button
              type="button"
              className="bento-btn ghost sm"
              disabled={busy}
              onClick={() => setResetPwdTarget(null)}
            >
              取消
            </button>
            <button
              type="submit"
              form="cloud-reset-pwd-form"
              className="bento-btn primary sm"
              disabled={resetPwdValue.length < 6 || busy}
            >
              确认重置密码
            </button>
          </div>
        }
      >
        {resetPwdTarget && (
          <form
            id="cloud-reset-pwd-form"
            className="cloud-modal-form"
            onSubmit={(ev) => void handleConfirmResetPwd(ev)}
          >
            <p className="crm-muted" style={{ margin: 0 }}>
              正在为 <strong>{resetPwdTarget.display_name}</strong>（@{resetPwdTarget.username}）设置新密码，重置后该成员原有登录会话将立即失效。
            </p>
            <label className="cloud-form-field">
              <span>新登录密码（至少 6 位）</span>
              <div className="cloud-pwd-input-wrap">
                <input
                  type={showResetPwd ? "text" : "password"}
                  autoFocus
                  value={resetPwdValue}
                  onChange={(e) => setResetPwdValue(e.target.value)}
                  placeholder="请输入至少 6 位新密码"
                  aria-label="重置新密码"
                />
                <button
                  type="button"
                  className="cloud-pwd-eye-btn"
                  aria-label={showResetPwd ? "隐藏重置密码" : "显示重置密码"}
                  onClick={() => setShowResetPwd((v) => !v)}
                >
                  {showResetPwd ? <EyeOff size={15} /> : <Eye size={15} />}
                </button>
              </div>
            </label>
          </form>
        )}
      </Dialog>
      )}

      {/* 弹窗 4：删除成员账号确认 */}
      {deleteTarget && (
      <Dialog
        open
        title="确认删除成员账号"
        onClose={() => !busy && setDeleteTarget(null)}
        footer={
          <div className="cloud-modal-footer-actions">
            <button
              type="button"
              className="bento-btn ghost sm"
              disabled={busy}
              onClick={() => setDeleteTarget(null)}
            >
              取消
            </button>
            <button
              type="button"
              className="bento-btn danger sm"
              disabled={busy}
              onClick={() => void handleConfirmDeleteUser()}
            >
              确认删除账号
            </button>
          </div>
        }
      >
        {deleteTarget && (
          <div className="cloud-modal-form">
            <p style={{ margin: 0 }}>
              确定永久删除账号 <strong>{deleteTarget.display_name}</strong>（@{deleteTarget.username}）吗？
            </p>
            <small className="crm-muted">
              删除后该账号无法再登录工作台，其名下绑定的采集推送令牌将自动停用；已沉淀在大区共享池中的客户公司与业务群记录保留不变。
            </small>
          </div>
        )}
      </Dialog>
      )}

      <header className="bento-overview-topbar">
        <div className="crm-page-heading">
          <Shield size={18} />
          <h1>应用后台管理</h1>
          <span className="bento-count-pill">{collectors.length} 席位</span>
        </div>
        <div className="bento-overview-actions">
          <button
            type="button"
            className="bento-btn ghost sm"
            disabled={loading}
            onClick={() => void loadAll()}
          >
            <RefreshCw size={13} className={loading ? "spin" : undefined} />
            <span>刷新状态</span>
          </button>
        </div>
      </header>

      <div className="cloud-admin-grid">
        {/* 1. 云端 AI 模型配置（单独一栏） */}
        <section className="crm-table-surface cloud-admin-card" aria-label="云端 AI 模型配置">
          <header className="cloud-admin-card-head">
            <div className="crm-section-title">
              <Cpu size={16} />
              <h2>云端 AI 模型配置</h2>
              {modelConfigured ? (
                <ModelConnectionStatus state={settings.model.connection_state} />
              ) : (
                <span className="bento-badge amber">尚未配置</span>
              )}
            </div>
            <div className="bento-asset-actions">
              <button
                type="button"
                className="bento-btn primary sm"
                onClick={() => setModelOpen(true)}
              >
                <Cpu size={13} />
                <span>{modelConfigured ? "修改云端模型" : "配置云端模型"}</span>
              </button>
            </div>
          </header>

          <div className="cloud-model-info-bar cloud-model-single-row">
            <div className="cloud-model-info-cell">
              <span className="crm-muted">当前启用模型</span>
              <strong>{settings.model?.model_id || "尚未接入模型"}</strong>
            </div>
            <div className="cloud-auto-org-inline-bar">
              <div className="cloud-auto-org-admin-left">
                <span className="crm-muted cloud-auto-org-label">AI 自动整理</span>
                <button
                  type="button"
                  aria-label="切换云端AI自动整理"
                  className={`bento-btn ${orgEnabled ? "ghost" : "primary"} xs`}
                  disabled={orgSaving}
                  onClick={() => void handleUpdateAutoOrganize({ enabled: !orgEnabled })}
                >
                  {orgEnabled ? <Pause size={12} /> : <Play size={12} />}
                  <span>{orgEnabled ? "已开启（点击暂停）" : "已暂停（点击开启）"}</span>
                </button>
              </div>
              <div
                className={`cloud-auto-org-interval-group${orgEnabled ? "" : " is-paused"}`}
                role="group"
                aria-label="AI 自动整理间隔"
              >
                {CLOUD_AUTO_ORGANIZE_INTERVALS.map((opt) => (
                  <button
                    key={opt.value}
                    type="button"
                    aria-label={`自动整理间隔 ${opt.label}`}
                    className={`bento-seg-btn${orgIntervalMinutes === opt.value ? " is-active" : ""}`}
                    disabled={orgSaving}
                    onClick={() => void handleUpdateAutoOrganize({ interval_minutes: opt.value })}
                  >
                    {opt.label}
                  </button>
                ))}
              </div>
              {onManualOrganize && (
                <button
                  type="button"
                  className="bento-btn ghost xs"
                  disabled={autoRunning || orgSaving}
                  onClick={() => onManualOrganize()}
                >
                  <RefreshCw size={12} className={autoRunning ? "spin" : undefined} />
                  <span>立即整理</span>
                </button>
              )}
            </div>
          </div>
        </section>

        {/* 2. 团队成员账号（右上角创建账号弹窗 + 编辑权限 / 重置密码 / 停用 / 删除） */}
        <section className="crm-table-surface cloud-admin-card" aria-label="团队成员账号">
          <header className="cloud-admin-card-head">
            <div className="crm-section-title">
              <Users size={16} />
              <h2>团队成员账号</h2>
              <span className="bento-badge muted">{users.length} 人</span>
            </div>
            <div className="bento-asset-actions">
              <button
                type="button"
                className="bento-btn primary sm"
                onClick={openCreateModal}
              >
                <UserPlus size={13} />
                <span>创建账号</span>
              </button>
            </div>
          </header>

          <table className="crm-archive-table is-subtable">
            <thead>
              <tr>
                <th>成员姓名 / 账号</th>
                <th>角色</th>
                <th>可访问区域</th>
                <th>状态</th>
                <th>账号操作</th>
              </tr>
            </thead>
            <tbody>
              {users.map((u) => {
                const isSelf = u.user_id === currentUserId;
                return (
                  <tr key={u.user_id}>
                    <td>
                      <strong>{u.display_name}</strong>{" "}
                      <span className="crm-muted">@{u.username}</span>
                    </td>
                    <td>
                      <span className={`bento-badge ${u.role === "admin" ? "amber" : "muted"}`}>
                        {u.role === "admin" ? "管理员" : "业务员"}
                      </span>
                    </td>
                    <td>
                      {u.allowed_regions.map((r) => formatRegionLabel(r)).join(" / ")}
                    </td>
                    <td>
                      <span className={`bento-badge ${u.active ? "green" : "muted"}`}>
                        {u.active ? "正常使用" : "已停用"}
                      </span>
                    </td>
                    <td>
                      <div className="bento-asset-actions">
                        <button
                          type="button"
                          className="bento-btn ghost xs"
                          aria-label={`编辑权限 ${u.username}`}
                          disabled={busy}
                          onClick={() => openEditModal(u)}
                        >
                          <Pencil size={12} />
                          <span>编辑权限</span>
                        </button>
                        <button
                          type="button"
                          className="bento-btn ghost xs"
                          aria-label={`重置密码 ${u.username}`}
                          disabled={busy}
                          onClick={() => openResetPwdModal(u)}
                        >
                          <KeyRound size={12} />
                          <span>重置密码</span>
                        </button>
                        {!isSelf && (
                          <>
                            <button
                              type="button"
                              className="bento-btn ghost xs"
                              aria-label={`${u.active ? "停用账号" : "启用账号"} ${u.username}`}
                              disabled={busy}
                              onClick={() => void handleToggleUserActive(u)}
                            >
                              {u.active ? "停用" : "启用"}
                            </button>
                            <button
                              type="button"
                              className="bento-btn danger xs"
                              aria-label={`删除账号 ${u.username}`}
                              disabled={busy}
                              onClick={() => setDeleteTarget(u)}
                            >
                              <Trash2 size={12} />
                              <span>删除</span>
                            </button>
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </section>

        {/* 3. 已绑定工作微信监控 */}
        <section className="crm-table-surface cloud-admin-card" aria-label="已绑定工作微信监控">
          <header className="cloud-admin-card-head">
            <div className="crm-section-title">
              <Radio size={16} />
              <h2>已绑定工作微信监控</h2>
            </div>
          </header>

          {collectors.length === 0 ? (
            <div className="cloud-admin-empty">暂无已绑定的工作微信席位。</div>
          ) : (
            <table className="crm-archive-table is-subtable">
              <thead>
                <tr>
                  <th>工作微信号 / 昵称</th>
                  <th>绑定成员</th>
                  <th>默认区域</th>
                  <th>在线心跳 / 微信版本</th>
                  <th>今日推送</th>
                  <th>应急处理</th>
                </tr>
              </thead>
              <tbody>
                {collectors.map((c) => (
                  <tr key={c.collector_wxid}>
                    <td>
                      <strong>{c.display_name}</strong>{" "}
                      <code className="crm-muted">{c.collector_wxid}</code>
                    </td>
                    <td>{c.owner_display_name || "未关联成员"}</td>
                    <td>{formatRegionLabel(c.default_region)}</td>
                    <td>
                      <span
                        className={`bento-badge ${
                          c.status === "online"
                            ? "green"
                            : c.status === "account_mismatch" ||
                                c.status === "wx_cli_error" ||
                                c.status === "wechat_locked"
                              ? "amber"
                              : "muted"
                        }`}
                      >
                        {c.status === "online"
                          ? "在线"
                          : c.status === "account_mismatch"
                            ? "切号熔断"
                            : c.status === "wx_cli_error"
                              ? "数据源异常"
                              : c.status === "wechat_locked"
                                ? "微信未解锁"
                                : "离线"}
                      </span>{" "}
                      {c.wechat_version && <small>v{c.wechat_version}</small>}{" "}
                      {c.last_heartbeat_at && (
                        <small className="crm-muted">
                          ({formatBeijingShortTime(c.last_heartbeat_at)})
                        </small>
                      )}
                      {c.last_error && (
                        <div className="ag-purge-error" style={{ marginTop: 4, fontSize: 12 }}>
                          {c.last_error}
                        </div>
                      )}
                    </td>
                    <td>{c.pushed_today_count} 条</td>
                    <td>
                      <div className="bento-asset-actions">
                        <button
                          type="button"
                          className="bento-btn ghost xs"
                          aria-label={`全量补拉历史 ${c.collector_wxid}`}
                          disabled={busy}
                          onClick={() => void handleTriggerResync180d(c.collector_wxid)}
                        >
                          <RefreshCw size={12} />
                          <span>全量补拉历史</span>
                        </button>
                        <button
                          type="button"
                          className="bento-btn danger xs"
                          aria-label={`解绑并清库 ${c.collector_wxid}`}
                          disabled={busy}
                          onClick={() => void handleForceUnbindCollector(c.collector_wxid)}
                        >
                          <Trash2 size={12} />
                          <span>解绑并清库</span>
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>

      </div>
    </section>
  );
}
