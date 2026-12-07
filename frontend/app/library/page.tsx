"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import Sidebar from "@/components/Sidebar";
import SettingsModal from "@/components/SettingsModal";
import ProfileModal from "@/components/ProfileModal";
import DocumentDetailModal, {
  DocumentModalTarget,
} from "@/components/DocumentDetailModal";
import { Icon, SettingsTab } from "@/components/FigmaIcons";
import { useAuth } from "@/context/AuthContext";
import { useChat } from "@/context/ChatContext";
import {
  LibraryDocument,
  deleteDocumentApi,
  downloadDocumentApi,
  getDocumentPreviewApi,
  getLibraryDocumentsApi,
} from "@/lib/api";
import {
  formatFileSize,
  formatUploadDate,
  getImageDataUrl,
  isImageAttachment,
} from "@/utils/attachment";

type TypeFilter = "all" | "text" | "image";
type SortOrder = "newest" | "oldest" | "name" | "largest";

function LibraryCard({
  doc,
  onInspect,
  onUseInChat,
  onDownload,
  onRequestDelete,
  onOpenConversation,
}: {
  doc: LibraryDocument;
  onInspect: (doc: LibraryDocument, prefetchedImageContent?: string) => void;
  onUseInChat: (doc: LibraryDocument, prefetchedImageContent?: string) => void;
  onDownload: (doc: LibraryDocument) => void;
  onRequestDelete: (doc: LibraryDocument) => void;
  onOpenConversation: (conversationId: string) => void;
}) {
  const isImg = isImageAttachment({
    document_id: doc.document_id,
    filename: doc.filename,
    mime_type: doc.mime_type,
    type: doc.type,
  });

  const [thumbState, setThumbState] = useState<{
    documentId: string;
    content?: string;
    mimeType?: string;
    failed?: boolean;
  } | null>(null);

  useEffect(() => {
    if (!isImg) return;
    let cancelled = false;

    getDocumentPreviewApi(doc.document_id)
      .then((res) => {
        if (cancelled) return;
        if (res?.content) {
          setThumbState({
            documentId: doc.document_id,
            content: res.content,
            mimeType: res.mime_type || doc.mime_type,
            failed: false,
          });
        } else {
          setThumbState({ documentId: doc.document_id, failed: true });
        }
      })
      .catch(() => {
        if (!cancelled) {
          setThumbState({ documentId: doc.document_id, failed: true });
        }
      });

    return () => {
      cancelled = true;
    };
  }, [doc.document_id, doc.mime_type, isImg]);

  const activeThumb =
    thumbState && thumbState.documentId === doc.document_id ? thumbState : null;
  const thumbContent = activeThumb?.content;
  const thumbMime = activeThumb?.mimeType || doc.mime_type;
  const thumbFailed = Boolean(activeThumb?.failed);

  const thumbUrl =
    isImg && thumbContent && !thumbFailed
      ? getImageDataUrl(
          {
            document_id: doc.document_id,
            filename: doc.filename,
            mime_type: thumbMime,
            type: doc.type,
          },
          thumbContent,
          thumbMime
        )
      : null;

  const sizeLabel = formatFileSize(doc.size_bytes);
  const dateLabel = formatUploadDate(doc.created_at);

  return (
    <article className="library-card">
      <button
        type="button"
        className="library-card-preview"
        onClick={() => onInspect(doc, thumbContent)}
        aria-label={`Open ${doc.filename}`}
      >
        {isImg ? (
          thumbUrl ? (
            <img
              src={thumbUrl}
              alt={doc.filename}
              className="library-card-image"
              onError={() =>
                setThumbState({ documentId: doc.document_id, failed: true })
              }
            />
          ) : (
            <div className="library-card-placeholder">
              <Icon name="image" size={28} />
              <span>{thumbFailed ? "Preview unavailable" : "Loading preview..."}</span>
            </div>
          )
        ) : (
          <div className="library-card-doc-preview">
            <div className="library-card-doc-badge">
              <Icon name="file" size={26} />
            </div>
            <span className="library-format-pill">{doc.file_type || "DOC"}</span>
          </div>
        )}
        <span className="library-card-kind-tag">
          {isImg ? doc.file_type || "Image" : doc.file_type || "Document"}
        </span>
      </button>

      <div className="library-card-body">
        <button
          type="button"
          className="library-card-title"
          title={doc.filename}
          onClick={() => onInspect(doc, thumbContent)}
        >
          {doc.filename}
        </button>

        <div className="library-card-meta">
          <span>{doc.file_type || (isImg ? "Image" : "Document")}</span>
          {sizeLabel && (
            <>
              <span aria-hidden="true">•</span>
              <span>{sizeLabel}</span>
            </>
          )}
          <span aria-hidden="true">•</span>
          <span>{dateLabel}</span>
        </div>

        <div className="library-card-source">
          {doc.source_conversation ? (
            <button
              type="button"
              className="library-card-source-btn"
              title={`Open conversation: ${doc.source_conversation.title}`}
              onClick={() => onOpenConversation(doc.source_conversation!.conversation_id)}
            >
              <Icon name="chat" size={13} />
              <span>{doc.source_conversation.title}</span>
            </button>
          ) : (
            <span className="library-card-unlinked">Not linked to a conversation</span>
          )}
        </div>

        <div className="library-card-actions">
          <button
            type="button"
            className="library-card-btn primary"
            title="Reference in a new conversation"
            onClick={() => onUseInChat(doc, thumbContent)}
          >
            <Icon name="plus" size={14} />
            <span>New chat</span>
          </button>

          <button
            type="button"
            className="icon-button library-card-icon-btn"
            title="Inspect preview & details"
            aria-label={`Inspect ${doc.filename}`}
            onClick={() => onInspect(doc, thumbContent)}
          >
            <Icon name="eye" size={15} />
          </button>

          <button
            type="button"
            className="icon-button library-card-icon-btn"
            title="Download original file"
            aria-label={`Download ${doc.filename}`}
            onClick={() => onDownload(doc)}
          >
            <Icon name="download" size={15} />
          </button>

          <button
            type="button"
            className="icon-button library-card-icon-btn danger"
            title="Delete file"
            aria-label={`Delete ${doc.filename}`}
            onClick={() => onRequestDelete(doc)}
          >
            <Icon name="trash" size={15} />
          </button>
        </div>
      </div>
    </article>
  );
}

export default function LibraryPage() {
  const router = useRouter();
  const { loading: authLoading, isAuthenticated, user } = useAuth();
  const { startNewChat, setActiveDocument, activeDocument, loadConversation } = useChat();

  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTab | null>(null);
  const [profileOpen, setProfileOpen] = useState(false);

  const [documents, setDocuments] = useState<LibraryDocument[]>([]);
  const [loadedForKey, setLoadedForKey] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);
  const [error, setError] = useState<string | null>(null);

  const [searchQuery, setSearchQuery] = useState("");
  const [typeFilter, setTypeFilter] = useState<TypeFilter>("all");
  const [formatFilter, setFormatFilter] = useState<string>("all");
  const [sortOrder, setSortOrder] = useState<SortOrder>("newest");

  const [inspectTarget, setInspectTarget] = useState<DocumentModalTarget | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<LibraryDocument | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [notice, setNotice] = useState("");

  const showNotice = (msg: string) => {
    setNotice(msg);
    setTimeout(() => setNotice(""), 3000);
  };

  const activeUserKey =
    !authLoading && isAuthenticated
      ? `${user?.username || "auth"}:${refreshTick}`
      : null;

  const loading = Boolean(activeUserKey && loadedForKey !== activeUserKey);

  const fetchDocuments = useCallback(() => {
    if (!isAuthenticated) return;
    setRefreshTick((t) => t + 1);
  }, [isAuthenticated]);

  useEffect(() => {
    if (!activeUserKey) return;
    let cancelled = false;

    getLibraryDocumentsApi()
      .then((items) => {
        if (cancelled) return;
        setDocuments(Array.isArray(items) ? items : []);
        setError(null);
        setLoadedForKey(activeUserKey);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : "Failed to load Library files");
        setLoadedForKey(activeUserKey);
      });

    return () => {
      cancelled = true;
    };
  }, [activeUserKey]);

  const counts = useMemo(() => {
    let docsCount = 0;
    let imagesCount = 0;
    const formats = new Set<string>();
    for (const item of documents) {
      if (item.type === "image") imagesCount += 1;
      else docsCount += 1;
      if (item.file_type) formats.add(item.file_type);
    }
    return {
      all: documents.length,
      text: docsCount,
      image: imagesCount,
      formats: Array.from(formats).sort(),
    };
  }, [documents]);

  const filteredDocuments = useMemo(() => {
    const needle = searchQuery.trim().toLowerCase();
    const list = documents.filter((doc) => {
      if (typeFilter !== "all" && doc.type !== typeFilter) return false;
      if (formatFilter !== "all" && doc.file_type !== formatFilter) return false;
      if (!needle) return true;
      const inName = (doc.filename || "").toLowerCase().includes(needle);
      const inFormat = (doc.file_type || "").toLowerCase().includes(needle);
      const inConv = (doc.source_conversation?.title || "").toLowerCase().includes(needle);
      return inName || inFormat || inConv;
    });

    const sorted = [...list];
    sorted.sort((a, b) => {
      if (sortOrder === "name") {
        return (a.filename || "").localeCompare(b.filename || "");
      }
      if (sortOrder === "largest") {
        return (b.size_bytes || 0) - (a.size_bytes || 0);
      }
      const timeA = a.created_at ? new Date(a.created_at).getTime() : 0;
      const timeB = b.created_at ? new Date(b.created_at).getTime() : 0;
      return sortOrder === "oldest" ? timeA - timeB : timeB - timeA;
    });

    return sorted;
  }, [documents, searchQuery, typeFilter, formatFilter, sortOrder]);

  const handleInspect = (doc: LibraryDocument, prefetchedImageContent?: string) => {
    setInspectTarget({
      document_id: doc.document_id,
      filename: doc.filename,
      mime_type: doc.mime_type,
      type: doc.type,
      content: prefetchedImageContent,
    });
  };

  const handleUseInNewChat = async (
    doc: LibraryDocument,
    prefetchedImageContent?: string
  ) => {
    await startNewChat();
    setActiveDocument({
      document_id: doc.document_id,
      filename: doc.filename,
      type: doc.type,
      mime_type: doc.mime_type,
      content: prefetchedImageContent,
    });
    router.push("/");
  };

  const handleDownload = async (doc: LibraryDocument) => {
    try {
      await downloadDocumentApi(doc.document_id, doc.filename);
    } catch (err: unknown) {
      showNotice(err instanceof Error ? err.message : "Failed to download file");
    }
  };

  const handleOpenConversation = async (convId: string) => {
    await loadConversation(convId);
    router.push("/");
  };

  const handleDeletedFromModal = (documentId: string) => {
    setDocuments((prev) => prev.filter((item) => item.document_id !== documentId));
    showNotice("File deleted from Library");
  };

  const handleConfirmCardDelete = async () => {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    try {
      await deleteDocumentApi(deleteTarget.document_id);
      if (activeDocument?.document_id === deleteTarget.document_id) {
        setActiveDocument(null);
      }
      setDocuments((prev) =>
        prev.filter((item) => item.document_id !== deleteTarget.document_id)
      );
      setDeleteTarget(null);
      showNotice("File deleted from Library");
    } catch (err: unknown) {
      showNotice(err instanceof Error ? err.message : "Failed to delete file");
    } finally {
      setDeleting(false);
    }
  };

  if (authLoading) {
    return (
      <main className="app" style={{ alignItems: "center", justifyContent: "center" }}>
        <div className="w-8 h-8 rounded-full border-2 border-accent border-t-transparent animate-spin" />
      </main>
    );
  }

  return (
    <div className={`app ${collapsed ? "sidebar-collapsed" : ""}`}>
      {sidebarOpen && (
        <button
          type="button"
          className="mobile-scrim"
          aria-label="Close navigation"
          onClick={() => setSidebarOpen(false)}
        />
      )}

      <Sidebar
        isOpen={sidebarOpen}
        setIsOpen={setSidebarOpen}
        collapsed={collapsed}
        setCollapsed={setCollapsed}
        openSettings={(tab) => setSettingsTab(tab)}
        openProfile={() => setProfileOpen(true)}
      />

      <main className="main">
        <header className="chat-header">
          <div className="header-location">
            <button
              type="button"
              className="icon-button show-sidebar"
              title="Open sidebar"
              onClick={() => {
                setCollapsed(false);
                setSidebarOpen(true);
              }}
            >
              <Icon name="panel" />
            </button>
            <span className="header-title">Library</span>
            {isAuthenticated && !loading && (
              <span className="library-header-count">
                {documents.length} {documents.length === 1 ? "file" : "files"}
              </span>
            )}
          </div>

          <div className="header-actions">
            {isAuthenticated && (
              <button
                type="button"
                className="icon-button"
                title="Refresh Library"
                aria-label="Refresh Library"
                onClick={fetchDocuments}
              >
                <Icon name="refresh" size={17} />
              </button>
            )}
          </div>
        </header>

        <div className="library-scroll">
          <div className="library-container">
            {!isAuthenticated ? (
              <div className="library-empty-state">
                <div className="library-empty-icon">
                  <Icon name="library" size={32} />
                </div>
                <h1>Sign in to view your Library</h1>
                <p>
                  Uploaded documents and images from your conversations appear here once you
                  are signed in.
                </p>
                <Link href="/login" className="btn-primary">
                  Log in to Axiom
                </Link>
              </div>
            ) : (
              <>
                <div className="library-intro">
                  <div>
                    <h1>Uploaded Files</h1>
                    <p>
                      Manage documents and images you uploaded across conversations. Axiom-edited
                      outputs remain in their original chats.
                    </p>
                  </div>
                </div>

                <div className="library-toolbar">
                  <div className="library-search-wrap">
                    <Icon name="search" size={16} />
                    <input
                      type="search"
                      className="library-search-input"
                      placeholder="Search by filename, format, or conversation..."
                      aria-label="Search uploaded files"
                      value={searchQuery}
                      onChange={(e) => setSearchQuery(e.target.value)}
                    />
                    {searchQuery && (
                      <button
                        type="button"
                        className="icon-button"
                        aria-label="Clear search"
                        onClick={() => setSearchQuery("")}
                      >
                        <Icon name="close" size={14} />
                      </button>
                    )}
                  </div>

                  <div className="library-filters-row">
                    <div className="library-type-tabs" role="tablist" aria-label="Filter by file category">
                      <button
                        type="button"
                        role="tab"
                        aria-selected={typeFilter === "all"}
                        className={`library-tab ${typeFilter === "all" ? "active" : ""}`}
                        onClick={() => setTypeFilter("all")}
                      >
                        All ({counts.all})
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={typeFilter === "text"}
                        className={`library-tab ${typeFilter === "text" ? "active" : ""}`}
                        onClick={() => setTypeFilter("text")}
                      >
                        Documents ({counts.text})
                      </button>
                      <button
                        type="button"
                        role="tab"
                        aria-selected={typeFilter === "image"}
                        className={`library-tab ${typeFilter === "image" ? "active" : ""}`}
                        onClick={() => setTypeFilter("image")}
                      >
                        Images ({counts.image})
                      </button>
                    </div>

                    <div className="library-selects">
                      <select
                        className="library-select"
                        aria-label="Filter by file format"
                        value={formatFilter}
                        onChange={(e) => setFormatFilter(e.target.value)}
                      >
                        <option value="all">All formats</option>
                        {counts.formats.map((fmt) => (
                          <option key={fmt} value={fmt}>
                            {fmt}
                          </option>
                        ))}
                      </select>

                      <select
                        className="library-select"
                        aria-label="Sort files"
                        value={sortOrder}
                        onChange={(e) => setSortOrder(e.target.value as SortOrder)}
                      >
                        <option value="newest">Newest first</option>
                        <option value="oldest">Oldest first</option>
                        <option value="name">Name (A–Z)</option>
                        <option value="largest">Largest first</option>
                      </select>
                    </div>
                  </div>
                </div>

                {loading ? (
                  <div className="library-loading-state">
                    <div className="w-7 h-7 rounded-full border-2 border-accent border-t-transparent animate-spin" />
                    <span>Loading your uploaded files...</span>
                  </div>
                ) : error ? (
                  <div className="library-empty-state">
                    <p className="library-error-text">{error}</p>
                    <button type="button" className="btn-secondary" onClick={fetchDocuments}>
                      Try again
                    </button>
                  </div>
                ) : documents.length === 0 ? (
                  <div className="library-empty-state">
                    <div className="library-empty-icon">
                      <Icon name="library" size={32} />
                    </div>
                    <h2>Your Library is empty</h2>
                    <p>
                      Attach a PDF, Word doc, CSV, Markdown, text file, or image in any
                      conversation and it will appear here for quick access.
                    </p>
                    <button
                      type="button"
                      className="btn-primary"
                      onClick={async () => {
                        await startNewChat();
                        router.push("/");
                      }}
                    >
                      Start a conversation
                    </button>
                  </div>
                ) : filteredDocuments.length === 0 ? (
                  <div className="library-empty-state">
                    <div className="library-empty-icon">
                      <Icon name="search" size={28} />
                    </div>
                    <h2>No matching files</h2>
                    <p>Try adjusting your search query or filters.</p>
                    <button
                      type="button"
                      className="btn-secondary"
                      onClick={() => {
                        setSearchQuery("");
                        setTypeFilter("all");
                        setFormatFilter("all");
                      }}
                    >
                      Reset filters
                    </button>
                  </div>
                ) : (
                  <div className="library-grid">
                    {filteredDocuments.map((doc) => (
                      <LibraryCard
                        key={doc.document_id}
                        doc={doc}
                        onInspect={handleInspect}
                        onUseInChat={handleUseInNewChat}
                        onDownload={handleDownload}
                        onRequestDelete={(item) => setDeleteTarget(item)}
                        onOpenConversation={handleOpenConversation}
                      />
                    ))}
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      </main>

      <DocumentDetailModal
        open={Boolean(inspectTarget)}
        target={inspectTarget}
        onClose={() => setInspectTarget(null)}
        onDeleted={handleDeletedFromModal}
      />

      {deleteTarget && (
        <div
          className="modal-backdrop"
          onClick={() => !deleting && setDeleteTarget(null)}
          role="dialog"
          aria-modal="true"
          aria-labelledby="delete-file-title"
        >
          <div className="rename-modal" onClick={(e) => e.stopPropagation()}>
            <h2 id="delete-file-title">Delete uploaded file?</h2>
            <p className="library-confirm-copy">
              Are you sure you want to permanently delete{" "}
              <strong>{deleteTarget.filename}</strong>? Existing conversation messages will
              remain, but the file can no longer be previewed or analyzed.
            </p>
            <div>
              <button
                type="button"
                onClick={() => setDeleteTarget(null)}
                disabled={deleting}
              >
                Cancel
              </button>
              <button
                type="button"
                className="library-danger-btn"
                onClick={handleConfirmCardDelete}
                disabled={deleting}
              >
                {deleting ? "Deleting..." : "Delete file"}
              </button>
            </div>
          </div>
        </div>
      )}

      {settingsTab && (
        <SettingsModal
          initialTab={settingsTab}
          open={Boolean(settingsTab)}
          onClose={() => setSettingsTab(null)}
        />
      )}

      {profileOpen && (
        <ProfileModal
          open={profileOpen}
          onClose={() => setProfileOpen(false)}
        />
      )}

      {notice && (
        <div className="toast" role="status">
          <Icon name="check" size={16} />
          <span>{notice}</span>
          <button
            type="button"
            aria-label="Dismiss notification"
            onClick={() => setNotice("")}
          >
            <Icon name="close" size={15} />
          </button>
        </div>
      )}
    </div>
  );
}
