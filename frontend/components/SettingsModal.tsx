"use client";

import React, { useState, useEffect, useRef } from "react";
import { createPortal } from "react-dom";
import { SettingsIcon, SettingsTab } from "@/components/FigmaIcons";
import { useAuth } from "@/context/AuthContext";
import {
  fetchSettings,
  updateSettings,
  fetchMemories,
  createMemory,
  updateMemory,
  deleteMemory,
  clearMemories,
} from "@/lib/settingsApi";
import { applyAppearanceToDom } from "@/utils/theme";

interface SettingsModalProps {
  initialTab?: SettingsTab;
  open: boolean;
  onClose: () => void;
}

interface MemoryItem {
  memory_id: string;
  category: string;
  key: string;
  memory: string;
  created_at: string;
  updated_at?: string;
}

const MEMORY_CATEGORY_OPTIONS = [
  { value: "instruction", label: "Instruction (behavior rule)" },
  { value: "preference", label: "Preference" },
  { value: "profession", label: "Profession" },
  { value: "education", label: "Education" },
  { value: "goal", label: "Goal" },
  { value: "skill", label: "Skill" },
  { value: "hobby", label: "Hobby" },
  { value: "personal", label: "Personal" },
  { value: "past_profession", label: "Past profession" },
  { value: "other", label: "Other" },
];

function Toggle({
  value,
  onChange,
  label,
  disabled = false,
}: {
  value: boolean;
  onChange: (value: boolean) => void;
  label: string;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-label={label}
      aria-checked={value}
      disabled={disabled}
      className={`setting-toggle ${value ? "on" : ""}`}
      onClick={() => onChange(!value)}
    >
      <span />
    </button>
  );
}

function Choices({
  value,
  options,
  onChange,
  label,
}: {
  value: string;
  options: string[];
  onChange: (value: string) => void;
  label: string;
}) {
  return (
    <div className="setting-choices" role="group" aria-label={label}>
      {options.map((option) => (
        <button
          type="button"
          aria-pressed={option.toLowerCase() === value.toLowerCase()}
          className={option.toLowerCase() === value.toLowerCase() ? "chosen" : ""}
          key={option}
          onClick={() => onChange(option.toLowerCase())}
        >
          {option}
        </button>
      ))}
    </div>
  );
}

interface SettingsDraft {
  theme: "dark" | "light";
  accent: string;
  compact: boolean;
  animations: boolean;
  responseLength: "short" | "balanced" | "detailed";
  markdown: boolean;
  personality: "adaptive" | "professional" | "creative";
  memoryEnabled: boolean;
  longTermMemory: boolean;
}

const DEFAULT_SETTINGS_DRAFT: SettingsDraft = {
  theme: "dark",
  accent: "#b2a0e8",
  compact: false,
  animations: true,
  responseLength: "balanced",
  markdown: true,
  personality: "adaptive",
  memoryEnabled: true,
  longTermMemory: true,
};

function parseSettingsDraft(
  settingsData: any,
  fallback: SettingsDraft = DEFAULT_SETTINGS_DRAFT
): SettingsDraft {
  if (!settingsData) return fallback;

  const rawLength = settingsData.ai?.response_length;
  const responseLength: SettingsDraft["responseLength"] =
    rawLength === "short" || rawLength === "balanced" || rawLength === "detailed"
      ? rawLength
      : fallback.responseLength;

  const rawPersonality = settingsData.ai?.personality;
  const personality: SettingsDraft["personality"] =
    rawPersonality === "adaptive" ||
    rawPersonality === "professional" ||
    rawPersonality === "creative"
      ? rawPersonality
      : fallback.personality;

  return {
    theme: settingsData.appearance?.theme === "light" ? "light" : "dark",
    accent: settingsData.appearance?.accent_color || fallback.accent,
    compact:
      settingsData.appearance?.compact_mode !== undefined
        ? Boolean(settingsData.appearance.compact_mode)
        : fallback.compact,
    animations:
      settingsData.appearance?.animations !== undefined
        ? settingsData.appearance.animations !== false
        : fallback.animations,
    responseLength,
    markdown:
      settingsData.ai?.markdown_enabled !== undefined
        ? settingsData.ai.markdown_enabled !== false
        : fallback.markdown,
    personality,
    memoryEnabled:
      settingsData.memory?.memory_enabled !== undefined
        ? settingsData.memory.memory_enabled !== false
        : fallback.memoryEnabled,
    longTermMemory:
      settingsData.memory?.allow_long_term_memory !== undefined
        ? settingsData.memory.allow_long_term_memory !== false
        : fallback.longTermMemory,
  };
}

function readDomSettingsDraft(): SettingsDraft {
  if (typeof document === "undefined") return DEFAULT_SETTINGS_DRAFT;
  const root = document.documentElement;
  return {
    ...DEFAULT_SETTINGS_DRAFT,
    theme: root.dataset.theme === "light" ? "light" : "dark",
    accent: root.style.getPropertyValue("--accent").trim() || DEFAULT_SETTINGS_DRAFT.accent,
    compact: root.dataset.compact === "true",
    animations: root.dataset.motion !== "false",
  };
}

function areSettingsEqual(a: SettingsDraft, b: SettingsDraft): boolean {
  return (
    a.theme === b.theme &&
    a.accent === b.accent &&
    a.compact === b.compact &&
    a.animations === b.animations &&
    a.responseLength === b.responseLength &&
    a.markdown === b.markdown &&
    a.personality === b.personality &&
    a.memoryEnabled === b.memoryEnabled &&
    a.longTermMemory === b.longTermMemory
  );
}

export default function SettingsModal({
  initialTab = "Appearance",
  open,
  onClose,
}: SettingsModalProps) {
  const { user, isAuthenticated } = useAuth();

  const [tab, setTab] = useState<SettingsTab>(initialTab);
  const [mounted, setMounted] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [savedSnapshot, setSavedSnapshot] = useState<SettingsDraft>(DEFAULT_SETTINGS_DRAFT);
  const [draft, setDraft] = useState<SettingsDraft>(DEFAULT_SETTINGS_DRAFT);
  const [memories, setMemories] = useState<MemoryItem[]>([]);
  const [newMemoryText, setNewMemoryText] = useState("");
  const [newMemoryCategory, setNewMemoryCategory] = useState("instruction");
  const [creatingMemory, setCreatingMemory] = useState(false);
  const [memoryBusyId, setMemoryBusyId] = useState<string | null>(null);
  const [memoryActionError, setMemoryActionError] = useState<string | null>(null);
  const [editingMemoryId, setEditingMemoryId] = useState<string | null>(null);
  const [editingMemoryText, setEditingMemoryText] = useState("");
  const [editingMemoryCategory, setEditingMemoryCategory] = useState("instruction");
  const [confirmClearAll, setConfirmClearAll] = useState(false);

  const modalRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const savedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const hasUnsavedChanges = !areSettingsEqual(draft, savedSnapshot);

  useEffect(() => {
    setMounted(true);
    return () => {
      if (savedTimerRef.current) clearTimeout(savedTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (open) {
      setTab(initialTab);
      setSaved(false);
      setSaveError(null);
      setLoadError(null);
      setMemoryActionError(null);
      setEditingMemoryId(null);
      setConfirmClearAll(false);
    }
  }, [open, initialTab]);

  // Load existing settings and memories
  useEffect(() => {
    if (!open) return;

    let cancelled = false;

    async function loadData() {
      setLoading(true);
      setLoadError(null);
      try {
        if (isAuthenticated) {
          const [settingsResult, memoriesResult] = await Promise.allSettled([
            fetchSettings(),
            fetchMemories(),
          ]);

          if (cancelled) return;

          if (settingsResult.status === "fulfilled" && settingsResult.value) {
            const loadedDraft = parseSettingsDraft(settingsResult.value);
            setSavedSnapshot(loadedDraft);
            setDraft(loadedDraft);
          } else {
            const reason =
              settingsResult.status === "rejected" && settingsResult.reason instanceof Error
                ? settingsResult.reason.message
                : "Failed to load settings";
            setLoadError(reason);
          }

          if (memoriesResult.status === "fulfilled" && Array.isArray(memoriesResult.value)) {
            setMemories(memoriesResult.value);
          }
        } else {
          const guestDraft = readDomSettingsDraft();
          setSavedSnapshot(guestDraft);
          setDraft(guestDraft);
          setMemories([]);
        }
      } catch (err) {
        if (!cancelled) {
          console.error("Failed to load settings:", err);
          setLoadError("Failed to load settings");
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    }

    loadData();

    return () => {
      cancelled = true;
    };
  }, [open, isAuthenticated, user?.username]);

  // Keep edits as unsaved local state until Save Settings is clicked
  const updateDraft = (patch: Partial<SettingsDraft>) => {
    if (savedTimerRef.current) {
      clearTimeout(savedTimerRef.current);
      savedTimerRef.current = null;
    }
    setSaved(false);
    setSaveError(null);
    setDraft((prev) => ({ ...prev, ...patch }));
  };

  const handleAddMemory = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = newMemoryText.trim();
    if (!trimmed || !isAuthenticated || creatingMemory) return;

    setCreatingMemory(true);
    setMemoryActionError(null);
    try {
      const created = await createMemory({
        memory: trimmed,
        category: newMemoryCategory,
        memory_type: "multi_value",
      });
      setMemories((prev) => [created, ...prev]);
      setNewMemoryText("");
      setConfirmClearAll(false);
    } catch (err) {
      setMemoryActionError(
        err instanceof Error ? err.message : "Failed to add memory"
      );
    } finally {
      setCreatingMemory(false);
    }
  };

  const startEditingMemory = (m: MemoryItem) => {
    setEditingMemoryId(m.memory_id);
    setEditingMemoryText(m.memory);
    setEditingMemoryCategory(m.category || "instruction");
    setMemoryActionError(null);
  };

  const handleSaveMemoryEdit = async (memoryId: string) => {
    const trimmed = editingMemoryText.trim();
    if (!trimmed || !isAuthenticated || memoryBusyId) return;

    setMemoryBusyId(memoryId);
    setMemoryActionError(null);
    try {
      const updated = await updateMemory(memoryId, {
        memory: trimmed,
        category: editingMemoryCategory,
      });
      setMemories((prev) =>
        prev.map((item) => (item.memory_id === memoryId ? updated : item))
      );
      setEditingMemoryId(null);
    } catch (err) {
      setMemoryActionError(
        err instanceof Error ? err.message : "Failed to update memory"
      );
    } finally {
      setMemoryBusyId(null);
    }
  };

  const handleDeleteMemory = async (memoryId: string) => {
    if (!isAuthenticated || memoryBusyId) return;

    setMemoryBusyId(memoryId);
    setMemoryActionError(null);
    try {
      await deleteMemory(memoryId);
      setMemories((prev) => prev.filter((item) => item.memory_id !== memoryId));
      if (editingMemoryId === memoryId) {
        setEditingMemoryId(null);
      }
    } catch (err) {
      setMemoryActionError(
        err instanceof Error ? err.message : "Failed to delete memory"
      );
    } finally {
      setMemoryBusyId(null);
    }
  };

  const handleClearAllMemories = async () => {
    if (!isAuthenticated || memoryBusyId === "__all__") return;

    setMemoryBusyId("__all__");
    setMemoryActionError(null);
    try {
      await clearMemories();
      setMemories([]);
      setEditingMemoryId(null);
      setConfirmClearAll(false);
    } catch (err) {
      setMemoryActionError(
        err instanceof Error ? err.message : "Failed to clear memories"
      );
    } finally {
      setMemoryBusyId(null);
    }
  };

  // Discard unsaved local edits and revert to last saved state
  const handleDiscard = () => {
    if (saving) return;
    if (savedTimerRef.current) {
      clearTimeout(savedTimerRef.current);
      savedTimerRef.current = null;
    }
    setDraft(savedSnapshot);
    setSaved(false);
    setSaveError(null);
  };

  // Keyboard navigation & escape key
  useEffect(() => {
    if (!open) return;
    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [open, onClose]);

  // Save full settings to backend
  const handleSave = async () => {
    if (saving) return;
    if (savedTimerRef.current) {
      clearTimeout(savedTimerRef.current);
      savedTimerRef.current = null;
    }

    setSaved(false);
    setSaveError(null);

    if (!isAuthenticated) {
      setSaveError("Please sign in to save settings.");
      return;
    }

    if (!hasUnsavedChanges) return;

    setSaving(true);
    try {
      const updated = await updateSettings({
        appearance: {
          theme: draft.theme,
          accent_color: draft.accent,
          compact_mode: draft.compact,
          animations: draft.animations,
        },
        ai: {
          response_length: draft.responseLength,
          markdown_enabled: draft.markdown,
          personality: draft.personality,
        },
        memory: {
          memory_enabled: draft.memoryEnabled,
          allow_long_term_memory: draft.longTermMemory,
        },
      });

      const persistedDraft = parseSettingsDraft(updated, draft);
      setSavedSnapshot(persistedDraft);
      setDraft(persistedDraft);

      applyAppearanceToDom({
        theme: persistedDraft.theme,
        accent_color: persistedDraft.accent,
        compact_mode: persistedDraft.compact,
        animations: persistedDraft.animations,
      });

      setSaved(true);
      savedTimerRef.current = setTimeout(() => {
        setSaved(false);
      }, 3000);
    } catch (e) {
      console.error("Failed to save settings:", e);
      setSaved(false);
      setSaveError(
        e instanceof Error && e.message
          ? e.message
          : "Failed to save settings. Please try again."
      );
    } finally {
      setSaving(false);
    }
  };

  if (!mounted || !open) return null;

  const tabs: SettingsTab[] = ["Appearance", "AI", "Memory", "About"];

  return createPortal(
    <div className="settings-backdrop" onClick={onClose}>
      <div
        ref={modalRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-title"
        className="settings-dialog"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Settings Navigation Sidebar */}
        <nav className="settings-nav" aria-label="Settings sections">
          <div className="settings-nav-title">Settings</div>

          {tabs.map((item) => (
            <button
              key={item}
              type="button"
              aria-current={tab === item ? "page" : undefined}
              className={tab === item ? "active" : ""}
              onClick={() => {
                setTab(item);
                if (contentRef.current) contentRef.current.scrollTop = 0;
              }}
            >
              <SettingsIcon tab={item} />
              <span>{item === "AI" ? "AI preferences" : item}</span>
            </button>
          ))}
        </nav>

        {/* Settings Main Content Area */}
        <section className="settings-main">
          <header className="settings-header">
            <div>
              <h2 id="settings-title">{tab === "AI" ? "AI preferences" : tab}</h2>
            </div>
            <button
              type="button"
              className="icon-button settings-close"
              aria-label="Close settings"
              onClick={onClose}
            >
              ×
            </button>
          </header>

          <div className="settings-body" ref={contentRef}>
            {loading ? (
              <div style={{ padding: "40px 0", textAlign: "center", color: "var(--muted)" }}>
                Loading settings...
              </div>
            ) : (
              <>
                {/* Appearance Tab */}
                {tab === "Appearance" && (
                  <>
                    <p className="settings-intro">A quieter workspace. Your kind of atmosphere.</p>
                    <div className="theme-previews" role="group" aria-label="Theme">
                      {(["light", "dark"] as const).map((t) => (
                        <button
                          type="button"
                          className={`theme-preview ${t} ${draft.theme === t ? "chosen" : ""}`}
                          key={t}
                          aria-pressed={draft.theme === t}
                          onClick={() => updateDraft({ theme: t })}
                        >
                          <span className="mini-window">
                            <i className="mini-sidebar" />
                            <i className="mini-message" />
                            <i className="mini-answer" />
                            <i className="mini-composer" />
                          </span>
                          <span className="theme-preview-label">
                            {t === "dark" ? "Graphite" : "Pearl"}
                            <span className="selection-circle">{draft.theme === t ? "✓" : ""}</span>
                          </span>
                        </button>
                      ))}
                    </div>

                    <div className="setting-row">
                      <div>
                        <h3>Accent color</h3>
                        <p>A subtle signature, never a distraction.</p>
                      </div>
                      <div className="accent-swatches">
                        {[
                          ["#b2a0e8", "Axiom purple"],
                          ["#91ada5", "Sage"],
                          ["#8fa9ce", "Slate blue"],
                          ["#c7a88c", "Sand"],
                        ].map(([color, label]) => (
                          <button
                            type="button"
                            key={label}
                            aria-label={label}
                            aria-pressed={draft.accent === color}
                            style={{ background: color }}
                            onClick={() => updateDraft({ accent: color })}
                          >
                            {draft.accent === color ? "✓" : ""}
                          </button>
                        ))}
                      </div>
                    </div>

                    <div className="setting-row">
                      <div>
                        <h3>Compact mode</h3>
                        <p>A little less spacing. More room for the conversation.</p>
                      </div>
                      <Toggle
                        label="Compact mode"
                        value={draft.compact}
                        onChange={(val) => updateDraft({ compact: val })}
                      />
                    </div>

                    <div className="setting-row">
                      <div>
                        <h3>Animations & depth</h3>
                        <p>Gentle movement and dimensional details.</p>
                      </div>
                      <Toggle
                        label="Animations and depth"
                        value={draft.animations}
                        onChange={(val) => updateDraft({ animations: val })}
                      />
                    </div>
                  </>
                )}

                {/* AI Tab */}
                {tab === "AI" && (
                  <>
                    <p className="settings-intro">Shape the way Axiom responds to you.</p>

                    <div className="setting-row stacked">
                      <div>
                        <h3>Response length</h3>
                        <p>Just enough detail, or room to go deeper.</p>
                      </div>
                      <Choices
                        label="Response length"
                        value={draft.responseLength}
                        options={["Short", "Balanced", "Detailed"]}
                        onChange={(v) =>
                          updateDraft({ responseLength: v as SettingsDraft["responseLength"] })
                        }
                      />
                    </div>

                    <div className="setting-row">
                      <div>
                        <h3>Markdown</h3>
                        <p>Use formatted headings, lists, and emphasis.</p>
                      </div>
                      <Toggle
                        label="Markdown"
                        value={draft.markdown}
                        onChange={(val) => updateDraft({ markdown: val })}
                      />
                    </div>

                    <div className="setting-row stacked">
                      <div>
                        <h3>Personality</h3>
                        <p>A tone that fits the way you think.</p>
                      </div>
                      <Choices
                        label="Personality"
                        value={draft.personality}
                        options={["Adaptive", "Professional", "Creative"]}
                        onChange={(v) =>
                          updateDraft({ personality: v as SettingsDraft["personality"] })
                        }
                      />
                    </div>
                  </>
                )}

                {/* Memory Tab */}
                {tab === "Memory" && (
                  <>
                    <p className="settings-intro">Continuity when you want it. Control, always.</p>

                    <div className="setting-row">
                      <div>
                        <h3>Enable memory</h3>
                        <p>Use saved memories and instructions across conversations.</p>
                      </div>
                      <Toggle
                        label="Enable memory"
                        value={draft.memoryEnabled}
                        onChange={(val) => updateDraft({ memoryEnabled: val })}
                      />
                    </div>

                    <div className={`setting-row ${!draft.memoryEnabled ? "setting-disabled" : ""}`}>
                      <div>
                        <h3>Long-term memory</h3>
                        <p>Automatically save useful details and rules from chats.</p>
                      </div>
                      <Toggle
                        label="Long-term memory"
                        disabled={!draft.memoryEnabled}
                        value={draft.memoryEnabled && draft.longTermMemory}
                        onChange={(val) => updateDraft({ longTermMemory: val })}
                      />
                    </div>

                    {isAuthenticated && (
                      <form
                        onSubmit={handleAddMemory}
                        style={{
                          marginTop: "16px",
                          padding: "12px",
                          borderRadius: "8px",
                          background: "var(--surface)",
                          border: "1px solid var(--border)",
                          display: "flex",
                          flexDirection: "column",
                          gap: "8px",
                        }}
                      >
                        <div style={{ display: "flex", gap: "8px", alignItems: "center", flexWrap: "wrap" }}>
                          <select
                            aria-label="New memory category"
                            value={newMemoryCategory}
                            onChange={(e) => setNewMemoryCategory(e.target.value)}
                            style={{
                              padding: "6px 8px",
                              borderRadius: "6px",
                              background: "var(--bg)",
                              color: "var(--text)",
                              border: "1px solid var(--border)",
                              fontSize: "12px",
                            }}
                          >
                            {MEMORY_CATEGORY_OPTIONS.map((opt) => (
                              <option key={opt.value} value={opt.value}>
                                {opt.label}
                              </option>
                            ))}
                          </select>
                          <input
                            type="text"
                            aria-label="Add instruction or memory"
                            placeholder="Add a persistent rule or memory (e.g. Always use Python examples)"
                            value={newMemoryText}
                            onChange={(e) => setNewMemoryText(e.target.value)}
                            style={{
                              flex: 1,
                              minWidth: "200px",
                              padding: "6px 10px",
                              borderRadius: "6px",
                              background: "var(--bg)",
                              color: "var(--text)",
                              border: "1px solid var(--border)",
                              fontSize: "13px",
                            }}
                          />
                          <button
                            type="submit"
                            className="settings-save"
                            disabled={creatingMemory || !newMemoryText.trim()}
                            style={{ padding: "6px 12px", fontSize: "12px" }}
                          >
                            {creatingMemory ? "Adding..." : "Add"}
                          </button>
                        </div>
                      </form>
                    )}

                    {memoryActionError && (
                      <p role="alert" style={{ color: "#f87171", fontSize: "12px", marginTop: "8px" }}>
                        {memoryActionError}
                      </p>
                    )}

                    {memories.length === 0 ? (
                      <div className="memory-empty">
                        <span className="memory-symbol">
                          <SettingsIcon tab="Memory" />
                        </span>
                        <h3>A clean slate.</h3>
                        <p>
                          No stored memories yet.
                          <br />
                          Your thoughts have room to grow.
                        </p>
                      </div>
                    ) : (
                      <div style={{ marginTop: "16px", display: "flex", flexDirection: "column", gap: "10px" }}>
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px" }}>
                          <h4 style={{ fontSize: "13px", fontWeight: 600, color: "var(--muted)", textTransform: "uppercase", margin: 0 }}>
                            Stored Memories ({memories.length})
                          </h4>
                          {isAuthenticated && (
                            confirmClearAll ? (
                              <div style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                                <button
                                  type="button"
                                  className="settings-discard"
                                  disabled={memoryBusyId === "__all__"}
                                  onClick={handleClearAllMemories}
                                  style={{ padding: "4px 8px", fontSize: "11px", color: "#f87171", borderColor: "#f87171" }}
                                >
                                  {memoryBusyId === "__all__" ? "Clearing..." : "Confirm clear"}
                                </button>
                                <button
                                  type="button"
                                  className="settings-discard"
                                  disabled={memoryBusyId === "__all__"}
                                  onClick={() => setConfirmClearAll(false)}
                                  style={{ padding: "4px 8px", fontSize: "11px" }}
                                >
                                  Cancel
                                </button>
                              </div>
                            ) : (
                              <button
                                type="button"
                                className="settings-discard"
                                onClick={() => setConfirmClearAll(true)}
                                style={{ padding: "4px 10px", fontSize: "11px" }}
                              >
                                Clear all
                              </button>
                            )
                          )}
                        </div>
                        {memories.map((m) => {
                          const isEditing = editingMemoryId === m.memory_id;
                          const isBusy = memoryBusyId === m.memory_id;
                          return (
                            <div
                              key={m.memory_id}
                              style={{
                                padding: "12px",
                                borderRadius: "8px",
                                background: "var(--surface)",
                                border: "1px solid var(--border)",
                                fontSize: "13px",
                              }}
                            >
                              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "6px", gap: "8px" }}>
                                <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                                  <span style={{ fontWeight: 600, color: "var(--accent)" }}>{m.category}</span>
                                  <span style={{ fontSize: "11px", color: "var(--muted)" }}>{m.key}</span>
                                </div>
                                {isAuthenticated && !isEditing && (
                                  <div style={{ display: "flex", gap: "6px" }}>
                                    <button
                                      type="button"
                                      className="settings-discard"
                                      disabled={isBusy}
                                      onClick={() => startEditingMemory(m)}
                                      style={{ padding: "2px 8px", fontSize: "11px" }}
                                    >
                                      Edit
                                    </button>
                                    <button
                                      type="button"
                                      className="settings-discard"
                                      disabled={isBusy}
                                      onClick={() => handleDeleteMemory(m.memory_id)}
                                      style={{ padding: "2px 8px", fontSize: "11px", color: "#f87171" }}
                                    >
                                      {isBusy ? "..." : "Delete"}
                                    </button>
                                  </div>
                                )}
                              </div>
                              {isEditing ? (
                                <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                                  <div style={{ display: "flex", gap: "6px", flexWrap: "wrap" }}>
                                    <select
                                      aria-label="Edit memory category"
                                      value={editingMemoryCategory}
                                      onChange={(e) => setEditingMemoryCategory(e.target.value)}
                                      style={{
                                        padding: "4px 8px",
                                        borderRadius: "6px",
                                        background: "var(--bg)",
                                        color: "var(--text)",
                                        border: "1px solid var(--border)",
                                        fontSize: "12px",
                                      }}
                                    >
                                      {MEMORY_CATEGORY_OPTIONS.map((opt) => (
                                        <option key={opt.value} value={opt.value}>
                                          {opt.label}
                                        </option>
                                      ))}
                                    </select>
                                    <input
                                      type="text"
                                      aria-label="Edit memory text"
                                      value={editingMemoryText}
                                      onChange={(e) => setEditingMemoryText(e.target.value)}
                                      style={{
                                        flex: 1,
                                        minWidth: "180px",
                                        padding: "4px 8px",
                                        borderRadius: "6px",
                                        background: "var(--bg)",
                                        color: "var(--text)",
                                        border: "1px solid var(--border)",
                                        fontSize: "13px",
                                      }}
                                    />
                                  </div>
                                  <div style={{ display: "flex", gap: "6px", justifyContent: "flex-end" }}>
                                    <button
                                      type="button"
                                      className="settings-discard"
                                      disabled={isBusy}
                                      onClick={() => setEditingMemoryId(null)}
                                      style={{ padding: "4px 8px", fontSize: "11px" }}
                                    >
                                      Cancel
                                    </button>
                                    <button
                                      type="button"
                                      className="settings-save"
                                      disabled={isBusy || !editingMemoryText.trim()}
                                      onClick={() => handleSaveMemoryEdit(m.memory_id)}
                                      style={{ padding: "4px 10px", fontSize: "11px" }}
                                    >
                                      {isBusy ? "Saving..." : "Save"}
                                    </button>
                                  </div>
                                </div>
                              ) : (
                                <p style={{ margin: 0, color: "var(--text)" }}>{m.memory}</p>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </>
                )}

                {/* About Tab */}
                {tab === "About" && (
                  <>
                    <div className="about-brand">
                      <h3>Axiom V2</h3>
                      <p>An intelligent AI assistant for exploration, reasoning, and productivity.</p>
                    </div>

                    <div className="setting-row">
                      <h3>Version</h3>
                      <span className="version-badge">2.0</span>
                    </div>

                    <div className="setting-row">
                      <h3>Built by</h3>
                      <span>Niyati Sompura</span>
                    </div>

                    <div className="setting-row stacked">
                      <div>
                        <h3>Original product stack</h3>
                        <p>The foundation of the Axiom product.</p>
                      </div>
                      <div className="stack-tags">
                        {["FastAPI", "GPT", "MongoDB", "Next.js"].map((t) => (
                          <span key={t}>{t}</span>
                        ))}
                      </div>
                    </div>
                  </>
                )}
              </>
            )}
          </div>

          <footer className="settings-footer">
            {saveError ? (
              <span className="settings-status error" role="alert">
                {saveError}
              </span>
            ) : loadError ? (
              <span className="settings-status error" role="alert">
                {loadError}
              </span>
            ) : saved ? (
              <span className="settings-status success" role="status">
                Settings saved successfully ✓
              </span>
            ) : !isAuthenticated ? (
              <span className="settings-status">Sign in to save settings</span>
            ) : hasUnsavedChanges ? (
              <span className="settings-status unsaved">Unsaved changes</span>
            ) : (
              <span className="settings-status">Save to apply changes</span>
            )}

            {(tab !== "About" || hasUnsavedChanges) && (
              <div className="settings-footer-actions">
                {hasUnsavedChanges && (
                  <button
                    type="button"
                    className="settings-discard"
                    disabled={saving}
                    onClick={handleDiscard}
                  >
                    Discard
                  </button>
                )}
                <button
                  type="button"
                  className="settings-save"
                  disabled={saving || !hasUnsavedChanges || !isAuthenticated}
                  onClick={handleSave}
                >
                  {saving ? "Saving..." : "Save Settings"}
                </button>
              </div>
            )}
          </footer>
        </section>
      </div>
    </div>,
    document.body
  );
}
