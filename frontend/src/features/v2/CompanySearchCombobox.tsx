import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { createPortal } from "react-dom";
import { Check, ChevronDown, Search, X } from "lucide-react";

export interface CompanySearchOption {
  id: string;
  label: string;
  sublabel?: string;
  badge?: string;
  searchText?: string;
}

export function CompanySearchCombobox({
  options,
  value = "",
  onSelect,
  placeholder = "输入公司名、微信名或店铺ID搜索…",
  ariaLabel = "搜索选择目标公司",
  clearOnSelect = false,
  disabled = false,
}: {
  options: CompanySearchOption[];
  value?: string;
  onSelect: (companyId: string) => void;
  placeholder?: string;
  ariaLabel?: string;
  clearOnSelect?: boolean;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [highlightIdx, setHighlightIdx] = useState(0);
  const [menuPos, setMenuPos] = useState<{ top: number; left: number; width: number }>({
    top: 0,
    left: 0,
    width: 320,
  });
  const rootRef = useRef<HTMLDivElement | null>(null);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);

  const selectedOption = useMemo(
    () => options.find((opt) => opt.id === value) || null,
    [options, value],
  );

  useEffect(() => {
    if (!clearOnSelect && selectedOption && !open) {
      setQuery(selectedOption.label);
    } else if (!clearOnSelect && !value && !open) {
      setQuery("");
    }
  }, [clearOnSelect, selectedOption, value, open]);

  useLayoutEffect(() => {
    if (!open || disabled) return;
    const syncPosition = () => {
      const rect = wrapRef.current?.getBoundingClientRect();
      if (!rect) return;
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 800;
      const width = Math.max(rect.width || 320, 260);
      const left = Math.max(12, Math.min(rect.left, vw - width - 12));
      const estimatedHeight = 264;
      const spaceBelow = vh - rect.bottom - 12;
      const top =
        spaceBelow >= estimatedHeight || rect.top < estimatedHeight
          ? rect.bottom + 6
          : Math.max(12, rect.top - estimatedHeight - 6);
      setMenuPos({ top, left, width });
    };
    syncPosition();
    window.addEventListener("resize", syncPosition);
    window.addEventListener("scroll", syncPosition, true);
    return () => {
      window.removeEventListener("resize", syncPosition);
      window.removeEventListener("scroll", syncPosition, true);
    };
  }, [open, disabled]);

  useEffect(() => {
    if (!open) return;
    const onDocMouseDown = (ev: MouseEvent) => {
      const target = ev.target as Node | null;
      if (!target) return;
      if (rootRef.current?.contains(target)) return;
      if (menuRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onWinEsc = (ev: globalThis.KeyboardEvent) => {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      ev.stopPropagation();
      setOpen(false);
    };
    document.addEventListener("mousedown", onDocMouseDown);
    window.addEventListener("keydown", onWinEsc, true);
    return () => {
      document.removeEventListener("mousedown", onDocMouseDown);
      window.removeEventListener("keydown", onWinEsc, true);
    };
  }, [open]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle || (!clearOnSelect && selectedOption && query === selectedOption.label)) {
      return options;
    }
    return options.filter((opt) =>
      `${opt.label} ${opt.sublabel || ""} ${opt.searchText || ""}`.toLowerCase().includes(needle),
    );
  }, [options, query, clearOnSelect, selectedOption]);

  const visibleOptions = useMemo(() => filtered.slice(0, 30), [filtered]);

  useEffect(() => {
    setHighlightIdx(0);
  }, [query, open]);

  useEffect(() => {
    if (!open) return;
    const el = menuRef.current?.querySelector<HTMLElement>(".bento-combo-opt.is-highlighted");
    el?.scrollIntoView?.({ block: "nearest" });
  }, [open, highlightIdx]);

  const pickOption = (opt: CompanySearchOption) => {
    onSelect(opt.id);
    setQuery(clearOnSelect ? "" : opt.label);
    setOpen(false);
  };

  const handleKeyDown = (ev: KeyboardEvent<HTMLInputElement>) => {
    if (ev.key === "ArrowDown") {
      ev.preventDefault();
      if (!open) {
        setOpen(true);
        return;
      }
      setHighlightIdx((prev) =>
        visibleOptions.length > 0 ? (prev + 1) % visibleOptions.length : 0,
      );
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      if (!open) {
        setOpen(true);
        return;
      }
      setHighlightIdx((prev) =>
        visibleOptions.length > 0
          ? (prev - 1 + visibleOptions.length) % visibleOptions.length
          : 0,
      );
    } else if (ev.key === "Enter") {
      if (open) {
        ev.preventDefault();
        if (visibleOptions[highlightIdx]) {
          pickOption(visibleOptions[highlightIdx]);
        }
      }
    } else if (ev.key === "Escape") {
      if (open) {
        ev.preventDefault();
        ev.stopPropagation();
        setOpen(false);
      }
    }
  };

  return (
    <div className="bento-combo-root" ref={rootRef}>
      <div
        ref={wrapRef}
        className={`bento-combo-wrap${open ? " is-open" : ""}${disabled ? " is-disabled" : ""}`}
      >
        <Search size={14} className="bento-combo-icon" />
        <input
          type="text"
          className="bento-combo-input"
          role="combobox"
          aria-expanded={open}
          aria-autocomplete="list"
          aria-label={ariaLabel}
          disabled={disabled}
          value={query}
          placeholder={placeholder}
          onFocus={() => setOpen(true)}
          onChange={(e) => {
            setQuery(e.target.value);
            setOpen(true);
            if (!clearOnSelect && value) {
              onSelect("");
            }
          }}
          onKeyDown={handleKeyDown}
        />
        {query && !disabled && (
          <button
            type="button"
            className="bento-combo-clear"
            aria-label="清空搜索词"
            onClick={() => {
              setQuery("");
              if (!clearOnSelect) onSelect("");
              setOpen(true);
            }}
          >
            <X size={13} />
          </button>
        )}
        <ChevronDown size={14} className={`bento-combo-chevron${open ? " is-open" : ""}`} />
      </div>

      {open &&
        !disabled &&
        createPortal(
          <div
            ref={menuRef}
            className="bento-combo-menu is-portal"
            style={{
              top: `${menuPos.top}px`,
              left: `${menuPos.left}px`,
              width: `${menuPos.width}px`,
            }}
            role="listbox"
            aria-label={`${ariaLabel}候选列表`}
            onMouseDown={(e) => e.stopPropagation()}
          >
            {visibleOptions.length === 0 ? (
              <div className="bento-combo-empty">未找到匹配的客户公司</div>
            ) : (
              visibleOptions.map((opt, idx) => {
                const selected = opt.id === value;
                return (
                  <button
                    key={opt.id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    className={`bento-combo-opt${idx === highlightIdx ? " is-highlighted" : ""}${selected ? " is-selected" : ""}`}
                    onMouseEnter={() => setHighlightIdx(idx)}
                    onClick={() => pickOption(opt)}
                  >
                    <div className="bento-combo-opt-main">
                      <span className="bento-combo-opt-title">{opt.label}</span>
                      {opt.sublabel && <span className="bento-combo-opt-sub">{opt.sublabel}</span>}
                    </div>
                    <div className="bento-combo-opt-right">
                      {opt.badge && <span className="bento-badge muted">{opt.badge}</span>}
                      {selected && <Check size={13} />}
                    </div>
                  </button>
                );
              })
            )}
          </div>,
          document.body,
        )}
    </div>
  );
}
