import { afterEach, expect, it, vi } from "vitest";
import { request, ApiError, messageFor } from "./client";
afterEach(() => vi.unstubAllGlobals());
it("refuses outbound and protocol-relative endpoints", async () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  await expect(request("https://outside.example/api")).rejects.toThrow();
  await expect(request("//outside.example/api")).rejects.toThrow();
  expect(fetch).not.toHaveBeenCalled();
});
it("preserves successful selections in a partial 409 response", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          code: "role_conflict",
          details: {
            updated: [{ role_version: 2 }],
            failed: [{ code: "role_version_conflict" }],
          },
        }),
        { status: 409 },
      ),
    ),
  );
  try {
    await request("/api/contacts/roles");
    throw Error("expected error");
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).details.updated).toHaveLength(1);
  }
});

it("attaches X-Requested-With header for CSRF protection and translates security error codes", async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ status: "ok" }), { status: 200 }),
  );
  vi.stubGlobal("fetch", fetchMock);
  await request("/api/health");
  expect(fetchMock).toHaveBeenCalledWith(
    "/api/health",
    expect.objectContaining({
      credentials: "same-origin",
      headers: expect.objectContaining({
        "X-Requested-With": "XMLHttpRequest",
      }),
    }),
  );
  expect(messageFor(new ApiError("login_rate_limited", 429))).toContain("登录尝试过于频繁");
  expect(messageFor(new ApiError("csrf_origin_mismatch", 403))).toContain("跨站请求");
  expect(messageFor(new ApiError("cloud_mode_forbidden", 403))).toContain("云端共用版");
});

it("translates v2 company, shipment, shop, purge, and model error codes into specific Chinese hints", () => {
  const genericServerMsg = "操作未完成，请核对当前状态";
  expect(
    messageFor(new ApiError("duplicate_shipment_order_no", 409, {}, genericServerMsg)),
  ).toContain("单号已存在");
  expect(
    messageFor(new ApiError("shop_already_bound_to_other_company", 409, {}, genericServerMsg)),
  ).toContain("其他公司");
  expect(
    messageFor(new ApiError("cannot_merge_same_company", 422, {}, genericServerMsg)),
  ).toContain("自身");
  expect(
    messageFor(new ApiError("company_not_found", 404, {}, genericServerMsg)),
  ).toContain("公司档案");
  expect(
    messageFor(new ApiError("confirm_phrase_mismatch", 422, {}, genericServerMsg)),
  ).toContain("确认永久移除");
  expect(
    messageFor(new ApiError("model_config_missing", 404, {}, genericServerMsg)),
  ).toContain("密钥");
  expect(
    messageFor(new ApiError("https_endpoint_required", 422, {}, genericServerMsg)),
  ).toContain("HTTPS");
});
