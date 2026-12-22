import { useEffect, useRef, useState } from "react";
import { Check, ChevronDown, UserCheck } from "lucide-react";
import type { CloudUserPublic } from "../../api/types";

export type OwnerPickerOption = {
  id: string;
  label: string;
  sublabel?: string;
};

export function OwnerPickerMenu({
  ariaLabel,
  buttonLabel,
  value,
  options,
  disabled = false,
  onSelect,
}: {
  ariaLabel: string;
  buttonLabel: string;
  value: string;
  options: OwnerPickerOption[];
  disabled?: boolean;
  onSelect: (nextValue: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDocDown = (ev: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(ev.target as Node)) {
        setOpen(false);
      }
    };
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.stopPropagation();
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onDocDown);
    window.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("mousedown", onDocDown);
      window.removeEventListener("keydown", onKey, true);
    };
  }, [open]);

  return (
    <div className="cloud-owner-picker" ref={wrapRef}>
      <button
        type="button"
        className={`bento-btn ghost sm cloud-owner-picker-btn${open ? " is-active" : ""}`}
        aria-label={ariaLabel}
        aria-haspopup="listbox"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => setOpen((v) => !v)}
      >
        <UserCheck size={13} />
        <span>{buttonLabel}</span>
        <ChevronDown size={13} />
      </button>

      {open && (
        <div className="cloud-owner-picker-menu" role="listbox" aria-label={ariaLabel}>
          {options.map((opt) => {
            const selected = opt.id === value;
            return (
              <button
                key={opt.id}
                type="button"
                role="option"
                aria-selected={selected}
                className={`cloud-owner-picker-opt${selected ? " is-selected" : ""}`}
                onClick={() => {
                  setOpen(false);
                  onSelect(opt.id);
                }}
              >
                <div className="cloud-owner-picker-copy">
                  <span>{opt.label}</span>
                  {opt.sublabel && <small>{opt.sublabel}</small>}
                </div>
                {selected && <Check size={13} />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}

export function buildOwnerFilterOptions(
  users: CloudUserPublic[],
  currentUserId?: string,
): OwnerPickerOption[] {
  const opts: OwnerPickerOption[] = [
    { id: "all", label: "全部负责人" },
    ...(currentUserId ? [{ id: currentUserId, label: "我负责的客户" }] : []),
    { id: "unassigned", label: "待指派公海" },
  ];
  const seen = new Set(opts.map((o) => o.id));
  for (const u of users) {
    if (!u.active || seen.has(u.user_id)) continue;
    seen.add(u.user_id);
    opts.push({
      id: u.user_id,
      label: u.display_name,
      sublabel: `@${u.username} · ${u.allowed_regions.map((r) => (r === "us" ? "美区" : "欧区")).join("/")}`,
    });
  }
  return opts;
}

export function buildOwnerAssignOptions(users: CloudUserPublic[]): OwnerPickerOption[] {
  const opts: OwnerPickerOption[] = [{ id: "", label: "移回待指派公海" }];
  for (const u of users) {
    if (!u.active) continue;
    opts.push({
      id: u.user_id,
      label: u.display_name,
      sublabel: `@${u.username} · ${u.allowed_regions.map((r) => (r === "us" ? "美区" : "欧区")).join("/")}`,
    });
  }
  return opts;
}
