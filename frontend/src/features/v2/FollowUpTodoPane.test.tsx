import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { V2MerchantTodo } from "../../api/types";
import { beijingOffsetDate } from "./beijingTime";
import { FollowUpTodoPane } from "./FollowUpTodoPane";

describe("FollowUpTodoPane single-list AI & manual todo workflow", () => {
  const aiTodo: V2MerchantTodo = {
    todo_id: "td-ai-1",
    contact_id: "m1",
    title: "核实平台未下单（共2批）：英国59件/2.01CBM",
    due_date: "2026-08-25",
    status: "open",
    source: "ai",
    evidence_msg_id: "msg-1",
    evidence_snippet: {
      message_id: "msg-1",
      sent_at: "2026-12-09T08:00:00Z",
      sender_label: "商家",
      text: "英国59件/2.01CBM，德国68件/2.31CBM",
    },
    completion_note: "",
    created_at: "2026-12-10T01:00:00Z",
    updated_at: "2026-12-10T01:00:00Z",
    completed_at: null,
  };

  const manualTodo: V2MerchantTodo = {
    todo_id: "td-man-1",
    contact_id: "m1",
    title: "发送德国班列报价表",
    due_date: "2026-12-12",
    status: "open",
    source: "manual",
    evidence_msg_id: null,
    evidence_snippet: null,
    completion_note: "",
    created_at: "2026-12-10T02:00:00Z",
    updated_at: "2026-12-10T02:00:00Z",
    completed_at: null,
  };

  it("renders a unified 待办列表 without 待确认建议 box and supports one-click AI reject", async () => {
    const user = userEvent.setup();
    const onUpdateTodo = vi.fn().mockResolvedValue(undefined);
    const onJumpToMessage = vi.fn();

    render(
      <FollowUpTodoPane
        todos={[aiTodo, manualTodo]}
        todosBusy={false}
        onCreateTodo={vi.fn().mockResolvedValue(true)}
        onUpdateTodo={onUpdateTodo}
        onJumpToMessage={onJumpToMessage}
      />,
    );

    expect(screen.queryByText(/待确认建议/)).toBeNull();
    expect(screen.getByText("待办列表（2）")).toBeInTheDocument();
    expect(screen.getByText("AI")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /看原文/ }));
    expect(onJumpToMessage).toHaveBeenCalledWith(aiTodo.evidence_snippet);

    await user.click(screen.getByRole("button", { name: "拒绝此 AI 待办" }));
    expect(onUpdateTodo).toHaveBeenCalledWith("td-ai-1", { status: "dismissed" });
  });

  it("supports inline editing of todo title and clearing/updating due date", async () => {
    const user = userEvent.setup();
    const onUpdateTodo = vi.fn().mockResolvedValue(undefined);

    render(
      <FollowUpTodoPane
        todos={[aiTodo]}
        todosBusy={false}
        onCreateTodo={vi.fn().mockResolvedValue(true)}
        onUpdateTodo={onUpdateTodo}
        onJumpToMessage={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: `修改待办：${aiTodo.title}` }));
    const editInput = screen.getByLabelText("编辑待办内容");
    await user.clear(editInput);
    await user.type(editInput, "跟进英国海派最新船期");
    await user.click(screen.getByRole("button", { name: "尽快" }));
    await user.click(screen.getByRole("button", { name: "保存修改" }));

    expect(onUpdateTodo).toHaveBeenCalledWith("td-ai-1", {
      title: "跟进英国海派最新船期",
      due_date: null,
    });
  });

  it("supports setting next follow-up time and next follow-up item when completing a todo", async () => {
    const user = userEvent.setup();
    const onUpdateTodo = vi.fn().mockResolvedValue(undefined);

    render(
      <FollowUpTodoPane
        todos={[manualTodo]}
        todosBusy={false}
        onCreateTodo={vi.fn().mockResolvedValue(true)}
        onUpdateTodo={onUpdateTodo}
        onJumpToMessage={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: `完成待办：${manualTodo.title}` }));
    await user.type(screen.getByPlaceholderText(/补充本次跟进结果/), "已发最新报价单");
    await user.type(screen.getByPlaceholderText(/下次跟进事项/), "跟进客户确认舱位");
    await user.click(screen.getByRole("button", { name: "3天后" }));
    await user.click(screen.getByRole("button", { name: "确认完成" }));

    expect(onUpdateTodo).toHaveBeenCalledWith("td-man-1", {
      status: "done",
      completion_note: "已发最新报价单",
      next_todo_title: "跟进客户确认舱位",
      next_due_date: beijingOffsetDate(3),
    });
  });
});
