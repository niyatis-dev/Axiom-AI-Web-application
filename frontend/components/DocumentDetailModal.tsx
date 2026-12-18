"use client";

import React, { useEffect, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import { useRouter, usePathname } from "next/navigation";
import { Icon } from "@/components/FigmaIcons";
import { useChat } from "@/context/ChatContext";
import {
  LibraryDocumentPreview,
  deleteDocumentApi,
  downloadDocumentApi,
  getLibraryDocumentPreviewApi,
  openDocumentOriginalApi,
} from "@/lib/api";
import {
  formatFileSize,
  formatUploadDate,
  getAttachmentFileType,
  getImageDataUrl,
  isImageAttachment,
} from "@/utils/attachment";

export interface DocumentModalTarget {
  document_id: string;
  filename: string;
  mime_type?: string;
  type?: string;
  content?: string;
}

interface DocumentDetailModalProps {
  open: boolean;
  target: DocumentModalTarget | null;
  onClose: () => void;
  onDeleted?: (documentId: string) => void;
}

const emptySubscribe = () => () => {};

interface FetchState {
  documentId: string;
  detail: LibraryDocumentPreview | null;
  error: string | null;
  notFound: boolean;
}

export default function DocumentDetailModal({
  open,
  target,
  onClose,
  onDeleted,
}: DocumentDetailModalProps) {
  const router = useRouter();
  const pathname = usePathname();
  const { startNewChat, setActiveDocument, activeDocument, loadConversation } = useChat();

  const mounted = useSyncExternalStore(
    emptySubscribe,
    () => true,
    () => false
  );
  const [fetchState, setFetchState] = useState<FetchState | null>(null);
  const [openingOriginal, setOpeningOriginal] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [confirmDeleteFor, setConfirmDeleteFor] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  const targetDocId = open ? target?.document_id || null : null;

  useEffect(() => {
    if (!targetDocId) return;

    let cancelled = false;

    getLibraryDocumentPreviewApi(targetDocId)
      .then((data) => {
        if (!cancelled) {
          setFetchState({
            documentId: targetDocId,
            detail: data,
            error: null,
            notFound: false,
          });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        const status = (err as { status?: number } | null)?.status;
        if (status === 404) {
          setFetchState({
            documentId: targetDocId,
            detail: null,
            error: null,
            notFound: true,
          });
        } else {
          setFetchState({
            documentId: targetDocId,
            detail: null,
            error: err instanceof Error ? err.message : "Failed to load file preview",
            notFound: false,
          });
        }
      });

    return () => {
      cancelled = true;
    };
  }, [targetDocId]);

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

  if (!mounted || !open || !target) return null;

  const currentFetch =
    fetchState && fetchState.documentId === target.document_id ? fetchState : null;
  const loading = !currentFetch;
  const detail = currentFetch?.detail ?? null;
  const error = currentFetch?.error ?? null;
  const notFound = currentFetch?.notFound ?? false;
  const confirmDelete = confirmDeleteFor === target.document_id;

  const displayDoc = detail || {
    document_id: target.document_id,
    filename: target.filename,
    type: target.type || "",
    mime_type: target.mime_type,
    file_type: getAttachmentFileType(target),
    content: target.content,
  };

  const isImg = isImageAttachment({
    document_id: displayDoc.document_id,
    filename: displayDoc.filename,
    mime_type: displayDoc.mime_type,
    type: displayDoc.type,
    content: displayDoc.content,
  });

  const imageSrc = isImg
    ? getImageDataUrl(
        {
          document_id: displayDoc.document_id,
          filename: displayDoc.filename,
          mime_type: displayDoc.mime_type,
          type: displayDoc.type,
        },
        detail?.content ?? target.content,
        detail?.mime_type ?? target.mime_type
      )
    : null;

  const fileTypeLabel = detail?.file_type || getAttachmentFileType(target);
  const sizeLabel = formatFileSize(detail?.size_bytes);
  const uploadDateLabel = formatUploadDate(detail?.created_at, true);

  const handleOpenOriginal = async () => {
    if (openingOriginal) return;
    setOpeningOriginal(true);
    setActionError(null);
    try {
      await openDocumentOriginalApi(displayDoc.document_id, displayDoc.filename);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : "Failed to open original file");
    } finally {
      setOpeningOriginal(false);
    }
  };

  const handleDownload = async () => {
    if (downloading) return;
    setDownloading(true);
    setActionError(null);
    try {
      await downloadDocumentApi(displayDoc.document_id, displayDoc.filename);
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : "Failed to download file");
    } finally {
      setDownloading(false);
    }
  };

  const handleUseInNewChat = async () => {
    await startNewChat();
    setActiveDocument({
      document_id: displayDoc.document_id,
      filename: displayDoc.filename,
      type: displayDoc.type || (isImg ? "image" : "text"),
      mime_type: displayDoc.mime_type,
      content: isImg ? (detail?.content ?? target.content) : undefined,
    });
    onClose();
    if (pathname !== "/") {
      router.push("/");
    }
  };

  const handleOpenSourceConversation = async () => {
    const convId = detail?.source_conversation?.conversation_id;
    if (!convId) return;
    await loadConversation(convId);
    onClose();
    if (pathname !== "/") {
      router.push("/");
    }
  };

  const handleConfirmDelete = async () => {
    if (deleting) return;
    setDeleting(true);
    setActionError(null);
    try {
      await deleteDocumentApi(displayDoc.document_id);
      if (activeDocument?.document_id === displayDoc.document_id) {
        setActiveDocument(null);
      }
      onDeleted?.(displayDoc.document_id);
      onClose();
    } catch (err: unknown) {
      setActionError(err instanceof Error ? err.message : "Failed to delete file");
    } finally {
      setDeleting(false);
    }
  };

  const modalContent = (
    <div
      className="modal-backdrop"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-labelledby="library-detail-title"
    >
      <div className="library-detail-modal" onClick={(e) => e.stopPropagation()}>
        <div className="library-detail-header">
          <div className="library-detail-title-wrap">
            <div className="message-document-icon">
              <Icon name={isImg ? "image" : "file"} size={18} />
            </div>
            <div className="library-detail-heading-text">
              <h2 id="library-detail-title" title={displayDoc.filename}>
                {displayDoc.filename}
              </h2>
              <span className="library-detail-subtitle">
                {fileTypeLabel}
                {sizeLabel ? ` • ${sizeLabel}` : ""}
                {detail?.created_at ? ` • Uploaded ${formatUploadDate(detail.created_at)}` : ""}
              </span>
            </div>
          </div>

          <button
            type="button"
            className="icon-button"
            aria-label="Close file preview"
            onClick={onClose}
          >
            <Icon name="close" size={18} />
          </button>
        </div>

        <div className="library-detail-body">
          <div className="library-detail-preview-pane">
            {loading ? (
              <div className="library-detail-state">
                <div className="w-6 h-6 rounded-full border-2 border-accent border-t-transparent animate-spin" />
                <span>Loading file preview...</span>
              </div>
            ) : notFound ? (
              <div className="library-detail-state">
                <Icon name="file" size={28} />
                <p>
                  This file is no longer in your Library. It may have been deleted while
                  preserving your conversation history.
                </p>
              </div>
            ) : error ? (
              <div className="library-detail-state">
                <p className="library-error-text">{error}</p>
              </div>
            ) : isImg ? (
              imageSrc ? (
                <div className="library-image-stage">
                  <img
                    src={imageSrc}
                    alt={displayDoc.filename}
                    className="library-detail-image"
                  />
                </div>
              ) : (
                <div className="library-detail-state">
                  <Icon name="image" size={28} />
                  <span>Image preview is unavailable.</span>
                </div>
              )
            ) : (
              <div className="library-text-stage">
                <div className="library-text-stage-header">
                  <span>Extracted Document Preview</span>
                  {typeof detail?.total_characters === "number" && (
                    <span>
                      {detail.total_characters.toLocaleString()} characters
                      {detail.preview_truncated ? " (truncated)" : ""}
                    </span>
                  )}
                </div>
                <pre className="library-detail-text">
                  {detail?.preview_text || "No extracted text preview is available for this file."}
                </pre>
              </div>
            )}
          </div>

          <aside className="library-detail-sidebar">
            <div className="library-meta-section">
              <h3>File Details</h3>
              <dl className="library-meta-list">
                <div>
                  <dt>Name</dt>
                  <dd title={displayDoc.filename}>{displayDoc.filename}</dd>
                </div>
                <div>
                  <dt>Format</dt>
                  <dd>
                    {fileTypeLabel}
                    {displayDoc.mime_type ? ` (${displayDoc.mime_type})` : ""}
                  </dd>
                </div>
                <div>
                  <dt>Size</dt>
                  <dd>{sizeLabel || "Unknown"}</dd>
                </div>
                <div>
                  <dt>Uploaded</dt>
                  <dd>{uploadDateLabel}</dd>
                </div>
                <div>
                  <dt>Source conversation</dt>
                  <dd>
                    {detail?.source_conversation ? (
                      <button
                        type="button"
                        className="library-source-link"
                        onClick={handleOpenSourceConversation}
                      >
                        <Icon name="chat" size={14} />
                        <span>{detail.source_conversation.title}</span>
                      </button>
                    ) : (
                      <span className="library-muted-text">Not linked to a conversation</span>
                    )}
                  </dd>
                </div>
              </dl>
            </div>

            {!notFound && !loading && (
              <div className="library-actions-section">
                <button
                  type="button"
                  className="library-action-btn primary"
                  onClick={handleUseInNewChat}
                >
                  <Icon name="plus" size={15} />
                  <span>Use in new conversation</span>
                </button>

                <button
                  type="button"
                  className="library-action-btn secondary"
                  onClick={handleDownload}
                  disabled={downloading}
                >
                  <Icon name="download" size={15} />
                  <span>{downloading ? "Downloading..." : "Download original"}</span>
                </button>

                {detail?.has_exact_original === false && (
                  <p className="library-legacy-note">
                    Uploaded before raw file storage was enabled; download provides extracted text.
                  </p>
                )}

                {!confirmDelete ? (
                  <button
                    type="button"
                    className="library-action-btn danger"
                    onClick={() => setConfirmDeleteFor(target.document_id)}
                  >
                    <Icon name="trash" size={15} />
                    <span>Delete from Library</span>
                  </button>
                ) : (
                  <div className="library-delete-confirm">
                    <p>
                      Delete <strong>{displayDoc.filename}</strong> permanently? Chat messages
                      will remain, but this file can no longer be previewed or analyzed.
                    </p>
                    <div className="library-delete-confirm-actions">
                      <button
                        type="button"
                        className="library-action-btn secondary"
                        onClick={() => setConfirmDeleteFor(null)}
                        disabled={deleting}
                      >
                        Cancel
                      </button>
                      <button
                        type="button"
                        className="library-action-btn danger-solid"
                        onClick={handleConfirmDelete}
                        disabled={deleting}
                      >
                        {deleting ? "Deleting..." : "Confirm delete"}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            {actionError && <div className="library-error-banner">{actionError}</div>}
          </aside>
        </div>
      </div>
    </div>
  );

  return createPortal(modalContent, document.body);
}
