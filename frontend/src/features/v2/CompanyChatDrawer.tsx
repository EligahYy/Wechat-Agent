import { useEffect, useRef } from "react";
import { MessageSquare, X } from "lucide-react";
import { MessageBrowser, type MessageJumpTarget } from "../messages/MessageBrowser";

export function CompanyChatDrawer({
  open,
  accountId,
  companyId,
  companyName,
  revision,
  jumpTarget = null,
  onClose,
}: {
  open: boolean;
  accountId: string;
  companyId: string | null;
  companyName: string;
  revision: number;
  jumpTarget?: MessageJumpTarget | null;
  onClose: () => void;
}) {
  const drawerRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape" || ev.defaultPrevented) return;
      if (
        document.querySelector('[role="dialog"][aria-modal="true"]') ||
        document.querySelector(".crm-calendar-popover") ||
        document.querySelector(".select-menu") ||
        document.querySelector(".bento-combo-menu")
      ) {
        return;
      }
      onClose();
    };
    const onOutsidePointerDown = (ev: PointerEvent) => {
      const target = ev.target as HTMLElement | null;
      if (!target) return;
      if (drawerRef.current?.contains(target)) return;
      if (
        target.closest(".crm-calendar-popover") ||
        target.closest(".crm-calendar-modal") ||
        target.closest(".select-menu") ||
        target.closest(".bento-combo-menu") ||
        target.closest(".lightbox-backdrop") ||
        target.closest('[role="dialog"]') ||
        target.closest("[data-chat-drawer-trigger]")
      ) {
        return;
      }
      onClose();
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onOutsidePointerDown);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onOutsidePointerDown);
    };
  }, [open, onClose]);

  if (!open || !companyId || !accountId) return null;

  return (
    <aside
      ref={drawerRef}
      className="bento-chat-drawer"
      aria-label={`微信沟通原文 - ${companyName}`}
    >
      <header className="bento-chat-drawer-head">
        <div className="bento-chat-drawer-title">
          <MessageSquare size={16} />
          <strong>{companyName}</strong>
          <span className="bento-badge muted">只读原文</span>
        </div>
        <button
          type="button"
          className="bento-icon-btn"
          aria-label="关闭沟通原文"
          onClick={onClose}
        >
          <X size={16} />
        </button>
      </header>
      <div className="bento-chat-drawer-body">
        <MessageBrowser
          contact={{ account_id: accountId, contact_id: `company:${companyId}` }}
          revision={revision}
          visible={open}
          jumpTarget={jumpTarget}
          compact
        />
      </div>
    </aside>
  );
}
