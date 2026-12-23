export class ApiError extends Error {
  constructor(
    public code: string,
    public status: number,
    public details: Record<string, any> = {},
    public serverMessage = "",
  ) {
    super(serverMessage || code);
  }
}
export async function request<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  if (!path.startsWith("/api/") || path.includes("\\") || path.includes("#"))
    throw new ApiError("invalid_api_path", 0);
  const response = await fetch(path, {
    ...init,
    credentials: "same-origin",
    headers: {
      "X-Requested-With": "XMLHttpRequest",
      ...(init.body ? { "Content-Type": "application/json" } : {}),
      ...init.headers,
    },
  });
  let data: any;
  try {
    data = await response.json();
  } catch {
    throw new ApiError("invalid_api_response", response.status);
  }
  if (!response.ok) {
    const nestedDetail =
      data && typeof data.detail === "object" && data.detail !== null ? data.detail : null;
    const errCode =
      (typeof data?.code === "string" && data.code) ||
      (typeof nestedDetail?.code === "string" && nestedDetail.code) ||
      "request_failed";
    const errDetails = data?.details || nestedDetail?.details || {};
    const errMsg =
      typeof data?.message === "string"
        ? data.message
        : typeof nestedDetail?.message === "string"
          ? nestedDetail.message
          : typeof data?.detail === "string"
            ? data.detail
            : "";
    throw new ApiError(errCode, response.status, errDetails, errMsg);
  }
  return data as T;
}
export type AttachmentFailureDiagnosis = {
  label: string;
  hint: string;
  retryable: boolean;
};

export function describeAttachmentFailureReason(
  reason?: string | null,
): AttachmentFailureDiagnosis | null {
  switch (reason) {
    case "media_not_cached_in_wechat":
    case "media_not_found":
      return {
        label: "本机微信未缓存该图",
        hint: "请在桌面微信点开该条消息加载原图后点击重试",
        retryable: true,
      };
    case "media_wxgf_ffmpeg_required":
      return {
        label: "WXGF 高清图需安装 ffmpeg",
        hint: "终端执行 brew install ffmpeg 并重启 wx-cli 后即可预览",
        retryable: true,
      };
    case "media_voice_ffmpeg_required":
      return {
        label: "语音转码需安装 ffmpeg",
        hint: "终端执行 brew install ffmpeg 并重启 wx-cli 后即可播放",
        retryable: true,
      };
    case "media_metadata_missing":
      return {
        label: "微信库缺少该图索引",
        hint: "该历史消息未包含图片 MD5（或为特殊表情/外链图），请在桌面微信查看",
        retryable: false,
      };
    case "media_message_not_found":
      return {
        label: "微信本地库未找到该消息",
        hint: "该记录可能来自外部导入或已在桌面微信清理",
        retryable: false,
      };
    case "media_v2_key_unavailable":
    case "media_decrypt_failed":
      return {
        label: "微信本地图片解密失败",
        hint: "请在桌面微信重新点开该图刷新本地缓存后重试",
        retryable: true,
      };
    case "media_wxgf_corrupted":
    case "media_wxgf_transcode_failed":
    case "media_voice_transcode_failed":
    case "media_transcode_failed":
      return {
        label: "微信媒体转码失败",
        hint: "请在桌面微信重新加载该消息后点击重试",
        retryable: true,
      };
    case "source_timeout":
      return {
        label: "读取微信媒体超时",
        hint: "本机微信库繁忙，点击重试即可重新加载",
        retryable: true,
      };
    case "source_account_mismatch":
      return {
        label: "登录微信与绑定账号不一致",
        hint: "请切回绑定的工作微信号后点击重试",
        retryable: true,
      };
    case "source_unreachable":
    case "source_unavailable":
    case "source_not_ready":
    case "source_config_invalid":
    case "source_token_not_configured":
    case "source_authentication_failed":
      return {
        label: "本机 wx-cli 未连接或未就绪",
        hint: "请确认本机 wx-cli 服务已启动且桌面微信已登录",
        retryable: true,
      };
    default:
      return null;
  }
}

export const messageFor = (error: unknown) => {
  if (
    error instanceof ApiError &&
    (error.code === "attachment_not_available" || error.code === "attachment_not_found")
  ) {
    const rawReason =
      error.details && typeof (error.details as Record<string, unknown>).reason === "string"
        ? ((error.details as Record<string, unknown>).reason as string)
        : null;
    const diag = describeAttachmentFailureReason(rawReason);
    if (diag) {
      return `${diag.label}（${diag.hint}）`;
    }
  }
  return error instanceof ApiError
    ? {
        auth_required: "请先登录云端工作台",
        invalid_credentials: "账号或密码错误",
        login_rate_limited: "登录尝试过于频繁，请 1 分钟后再试",
        csrf_origin_mismatch: "跨站请求校验未通过，请刷新页面后重试",
        cloud_mode_forbidden: "云端共用版已禁用单机操作，请通过工作微信采集器同步",
        invalid_old_password: "原密码不正确",
        admin_required: "仅管理员可执行此操作",
        forbidden_admin_only: "仅管理员可执行此操作",
        forbidden_company_access: "无权访问他人负责的客户档案",
        forbidden_region: "当前账号未开通该大区权限",
        collector_account_mismatch: "采集器登录微信号与绑定工作号不一致，已自动熔断暂停",
        invalid_region: "无效的大区参数",
        message_cursor_stale: "原文已更新，请重新加载",
        message_cursor_invalid: "分页信息已失效，请重新加载",
        messages_not_found: "该联系人的原文不可用",
        archive_not_found: "当前账号下没有这份归档",
        contact_not_found: "该联系人不存在或已被删除",
        invalid_follow_up_date: "下次跟进日期格式应为 YYYY-MM-DD",
        model_not_configured: "请先前往设置页配置模型服务",
        model_connect_timeout: "连接模型服务超时，请检查网络或接口地址",
        model_timeout: "模型响应超时，请稍后重试",
        model_unreachable: "无法连接模型服务，请检查接口地址与网络",
        model_http_error: error.serverMessage || "模型服务返回异常，请检查模型配置",
        model_response_invalid: "模型返回格式异常，请稍后重试",
        output_invalid: "模型未返回有效的结构化结果，请重试",
        model_version_conflict: "模型配置已变化，请关闭后重新打开以加载最新版本",
        model_new_key_required: "首次配置或更换服务地址时需要填写新密钥",
        credential_unavailable: "无法访问本机 Keychain，请检查钥匙串权限",
        credential_missing: "本机密钥不存在，请重新保存密钥",
        model_check_running: "连接检查正在进行，请稍后查看结果",
        model_check_stale: "检查期间配置已变化，请检查当前新版本",
        model_settings_write_failed: "配置未保存，请稍后重试",
        model_check_failed: "连接检查未完成，请稍后重试",
        import_preview_expired: "预览已过期，请重新预览后导入",
        import_preview_not_found: "预览已失效，请重新预览",
        import_write_failed: "导入未完成，原文已回滚，可重试",
        import_too_large: "文件或请求过大，请使用不超过2MB的文件",
        import_too_many_rows: "文件超过5000行，请拆分后导入",
        import_encoding_invalid: "请使用UTF-8编码的文件",
        import_content_invalid: "文件内容无法解析，请检查CSV或JSON格式",
        import_columns_invalid: "列名缺失、重复或过长，请检查文件",
        import_empty: "文件内没有可导入的记录",
        import_rows_required: "JSON文件需要使用记录数组格式",
        import_request_invalid: "导入信息无效，请重新选择文件并核对字段",
        import_content_type_required: "导入请求格式无效，请刷新页面后重试",
        attachment_not_available: "附件尚未获取或本机文件缺失",
        attachment_not_found: "附件引用不存在",
        settings_version_conflict: "设置已被修改，请刷新后重试",
        account_binding_required: "请先归档微信资料或配置工作账号",
        account_scope_forbidden: "当前工作账号不匹配",
        operation_already_active: "这个范围已有任务正在进行",
        database_unavailable: "本地数据库不可用",
        company_not_found: "未找到该公司档案，可能已被合并或删除",
        company_name_required: "请填写公司名称",
        cannot_merge_same_company: "不能将公司档案合并到自身",
        contact_id_required: "请选择要关联的微信联系人",
        primary_contact_not_bound: "主沟通人必须先绑定在当前公司名下",
        shop_id_required: "请填写店铺 ID",
        shop_already_bound_to_other_company: "该店铺 ID 已绑定在其他公司名下，请核对或合并公司",
        shipment_not_found: "未找到该备货记录，请刷新后重试",
        duplicate_shipment_order_no: "该备货单号已存在于当前公司档案，请勿重复录入",
        todo_not_found: "未找到该待办事项，可能已办结或被合并",
        todo_title_required: "请填写待办标题",
        due_date_required: "请选择顺延跟进日期",
        note_required: "请填写跟进备注内容",
        resource_conflict: "数据存在唯一性冲突（如单号或店铺已占用），请刷新后核对",
        confirm_phrase_mismatch: "请输入确认口令「确认永久移除」",
        empty_purge_targets: "请先选择要永久移除的联系人",
        invalid_purge_target: "不能移除本人工作号或无效联系人",
        model_config_missing: "未找到已保存的 API 密钥，请先填写并保存配置",
        credential_empty: "API 密钥不能为空",
        credential_invalid: "API 密钥格式无效，请重新填写",
        https_endpoint_required: "模型接口地址必须使用 HTTPS（本机回环地址除外）",
        output_exceeds_context: "最大输出 Token 不能超过上下文上限",
        output_limit_exceeds_context: "最大输出 Token 不能超过上下文上限",
        interval_minutes_out_of_range: "自动同步间隔需在 5 至 1440 分钟之间",
        message_focus_not_found: "未找到对应聊天原文消息",
        invalid_stage: "无效的跟进阶段",
        invalid_blocker_type: "无效的卡点类型",
        invalid_followup_mode: "无效的跟进模式",
        invalid_channel: "无效的运输渠道",
        invalid_shipment_status: "无效的备货状态",
        invalid_todo_status: "无效的待办状态",
      }[error.code] || error.serverMessage || "操作未完成，请重试"
    : "连接失败，请确认服务已启动";
};
