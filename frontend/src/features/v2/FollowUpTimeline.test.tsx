import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { V2FollowUpLog } from "../../api/types";
import { FollowUpTimeline } from "./FollowUpTimeline";

describe("FollowUpTimeline manual edit & delete", () => {
  const sampleLog: V2FollowUpLog = {
    id: 42,
    action_type: "check_in",
    stage_before: "询价中",
    stage_after: "询价中",
    note: "初版跟进记录有错字",
    next_follow_up_at: "2026-12-15",
    created_at: "2026-12-10T03:00:00Z",
  };

  it("supports inline editing of follow-up log note & next date and deleting a log entry", async () => {
    const user = userEvent.setup();
    const onUpdateLog = vi.fn().mockResolvedValue(true);
    const onDeleteLog = vi.fn().mockResolvedValue(undefined);

    render(
      <FollowUpTimeline
        logs={[sampleLog]}
        busy={false}
        onUpdateLog={onUpdateLog}
        onDeleteLog={onDeleteLog}
      />,
    );

    await user.click(screen.getByRole("button", { name: "修改跟进记录 #42" }));
    const noteInput = screen.getByLabelText("编辑跟进记录内容");
    await user.clear(noteInput);
    await user.type(noteInput, "已修正：发了德国海派13.5/kg报价");
    const dateInput = screen.getByLabelText("编辑下次跟进日期");
    await user.clear(dateInput);
    await user.type(dateInput, "2026-12-18");
    await user.click(screen.getByRole("button", { name: "保存记录修改" }));

    expect(onUpdateLog).toHaveBeenCalledWith(42, {
      note: "已修正：发了德国海派13.5/kg报价",
      next_follow_up_at: "2026-12-18",
    });

    await user.click(screen.getByRole("button", { name: "删除跟进记录 #42" }));
    expect(onDeleteLog).toHaveBeenCalledWith(42);
  });
});
