"use client";

import React, { useState, useEffect } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeHighlight from "rehype-highlight";
import "highlight.js/styles/github-dark.css";
import { Icon, Mark } from "@/components/FigmaIcons";
import { useChat, GeneratedFileAttachment } from "@/context/ChatContext";
import { useAuth } from "@/context/AuthContext";
import {
  getDocumentPreviewApi,
  getGeneratedFilePreviewApi,
  downloadGeneratedFileApi,
} from "@/lib/api";
import {
  formatFileSize,
  getAttachmentFileType,
  getImageDataUrl,
  isImageAttachment,
} from "@/utils/attachment";
import DocumentDetailModal from "@/components/DocumentDetailModal";

interface MessageBubbleProps {
  role: "user" | "assistant" | "system";
  content: string;
  index: number;
  isLast?: boolean;
  document?: {
    document_id: string;
    filename: string;
    mime_type?: string;
    type?: string;
    content?: string;
  };
  generatedFile?: GeneratedFileAttachment;
}

export default function MessageBubble({
  role,
  content,
  index,
  document,
  generatedFile,
}: MessageBubbleProps) {
  const isUser = role === "user";
  const { regenerateResponse, editMessage } = useChat();
  const { user } = useAuth();

  const [copied, setCopied] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const [editContent, setEditContent] = useState(content);
  const [isSaving, setIsSaving] = useState(false);
  const [fetchedImage, setFetchedImage] = useState<{
    documentId: string;
    content: string;
    mimeType?: string;
  } | null>(null);
  const [isLoadingImage, setIsLoadingImage] = useState(false);
  const [imageLoadFailed, setImageLoadFailed] = useState(false);
  const [generatedPreview, setGeneratedPreview] = useState<{
    fileId: string;
    content?: string;
    mimeType?: string;
    previewText?: string;
    failed?: boolean;
  } | null>(null);
  const [showTextPreview, setShowTextPreview] = useState(false);
  const [isDownloading, setIsDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [attachmentModalOpen, setAttachmentModalOpen] = useState(false);

  const isImage = Boolean(document && isImageAttachment(document));
  const documentId = document?.document_id;
  const inlineImageContent = document?.content;
  const generatedFileId = generatedFile?.file_id;
  const isGeneratedImage = Boolean(
    generatedFile &&
      isImageAttachment({
        document_id: generatedFile.file_id,
        filename: generatedFile.filename,
        mime_type: generatedFile.mime_type,
        type: generatedFile.type,
      })
  );
  const isLoadingGeneratedPreview = Boolean(
    !isUser &&
      generatedFileId &&
      isGeneratedImage &&
      generatedPreview?.fileId !== generatedFileId
  );
  const generatedPreviewFailed = Boolean(
    generatedPreview?.fileId === generatedFileId && generatedPreview?.failed
  );

  useEffect(() => {
    setImageLoadFailed(false);

    if (!isUser || !documentId || !isImage || inlineImageContent) {
      setIsLoadingImage(false);
      return;
    }

    let cancelled = false;
    setIsLoadingImage(true);

    getDocumentPreviewApi(documentId)
      .then((res) => {
        if (cancelled) return;
        if (res?.content) {
          setFetchedImage({
            documentId,
            content: res.content,
            mimeType: res.mime_type,
          });
        } else {
          setImageLoadFailed(true);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setImageLoadFailed(true);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setIsLoadingImage(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [isUser, documentId, isImage, inlineImageContent]);

  useEffect(() => {
    if (isUser || !generatedFileId || !isGeneratedImage) {
      return;
    }

    let cancelled = false;

    getGeneratedFilePreviewApi(generatedFileId)
      .then((res) => {
        if (cancelled) return;
        if (res?.content) {
          setGeneratedPreview({
            fileId: generatedFileId,
            content: res.content,
            mimeType: res.mime_type,
          });
        } else {
          setGeneratedPreview({ fileId: generatedFileId, failed: true });
        }
      })
      .catch(() => {
        if (!cancelled) {
          setGeneratedPreview({ fileId: generatedFileId, failed: true });
        }
      });

    return () => {
      cancelled = true;
    };
  }, [isUser, generatedFileId, isGeneratedImage]);

  const handleDownloadGeneratedFile = async () => {
    if (!generatedFile || isDownloading) return;
    setIsDownloading(true);
    setDownloadError(null);
    try {
      await downloadGeneratedFileApi(generatedFile.file_id, generatedFile.filename);
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : "Download failed";
      setDownloadError(msg);
    } finally {
      setIsDownloading(false);
    }
  };

  const userName = user?.username || "You";
  const avatarLetter = (userName || "Y").charAt(0).toUpperCase();

  const isThinking = !isUser && content === "Thinking...";

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(content);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch (e) {
      console.error("Failed to copy:", e);
    }
  };

  const handleSaveEdit = async () => {
    const trimmed = editContent.trim();
    if (!trimmed || trimmed === content) {
      setIsEditing(false);
      return;
    }
    setIsSaving(true);
    try {
      await editMessage(index, trimmed);
      setIsEditing(false);
    } catch (e) {
      console.error("Error saving edit:", e);
    } finally {
      setIsSaving(false);
    }
  };

  if (isThinking) {
    return (
      <div className="thinking" role="status">
        <Mark size={20} />
        <span>
          Axiom is thinking<span className="thinking-dots">...</span>
        </span>
      </div>
    );
  }

  if (isUser) {
    return (
      <article className="user-message">
        <div className="message-eyebrow">
          <span>{userName}</span>
          <span className="tiny-avatar">{avatarLetter}</span>
        </div>

        <div className="user-bubble">
          {document && (() => {
            const fileTypeLabel = getAttachmentFileType(document);
            const activeFetched =
              fetchedImage?.documentId === document.document_id ? fetchedImage : null;
            const imageSrc = isImage
              ? getImageDataUrl(document, activeFetched?.content, activeFetched?.mimeType)
              : null;

            if (isImage && !imageLoadFailed) {
              return (
                <button
                  type="button"
                  className="message-attachment-card is-image is-clickable"
                  aria-label={`Open ${document.filename} preview`}
                  title={`Open ${document.filename}`}
                  onClick={() => setAttachmentModalOpen(true)}
                >
                  {imageSrc ? (
                    <img
                      src={imageSrc}
                      alt={document.filename}
                      className="message-attachment-thumb"
                      onError={() => setImageLoadFailed(true)}
                    />
                  ) : isLoadingImage ? (
                    <div className="message-attachment-loading">Loading preview...</div>
                  ) : null}
                  <div className="message-attachment-meta">
                    <div className="message-attachment-info">
                      <span className="message-attachment-name" title={document.filename}>
                        {document.filename}
                      </span>
                      <span className="message-attachment-type">{fileTypeLabel} • Image</span>
                    </div>
                  </div>
                </button>
              );
            }

            return (
              <button
                type="button"
                className="message-attachment-card is-document is-clickable"
                aria-label={`Open ${document.filename} preview`}
                title={`Open ${document.filename}`}
                onClick={() => setAttachmentModalOpen(true)}
              >
                <div className="message-document-card">
                  <div className="message-document-icon">
                    <Icon name="file" size={16} />
                  </div>
                  <div className="message-attachment-info">
                    <span className="message-attachment-name" title={document.filename}>
                      {document.filename}
                    </span>
                    <span className="message-attachment-type">
                      {fileTypeLabel} {isImage ? "• Image" : "• Document"}
                    </span>
                  </div>
                </div>
              </button>
            );
          })()}

          {isEditing ? (
            <div style={{ display: "flex", flexDirection: "column", gap: "8px", width: "100%" }}>
              <textarea
                value={editContent}
                onChange={(e) => setEditContent(e.target.value)}
                style={{
                  width: "100%",
                  minHeight: "60px",
                  background: "var(--surface)",
                  color: "var(--text)",
                  border: "1px solid var(--border)",
                  borderRadius: "8px",
                  padding: "8px",
                  fontSize: "14px",
                  fontFamily: "inherit",
                }}
              />
              <div style={{ display: "flex", gap: "8px", justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="icon-button"
                  onClick={() => {
                    setEditContent(content);
                    setIsEditing(false);
                  }}
                  style={{ fontSize: "12px", width: "auto", padding: "4px 8px" }}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleSaveEdit}
                  disabled={isSaving}
                  style={{
                    background: "var(--accent)",
                    color: "var(--bg)",
                    border: "none",
                    borderRadius: "6px",
                    padding: "4px 12px",
                    fontSize: "12px",
                    fontWeight: 600,
                    cursor: "pointer",
                  }}
                >
                  {isSaving ? "Saving..." : "Save"}
                </button>
              </div>
            </div>
          ) : (
            <span>{content}</span>
          )}
        </div>

        {!isEditing && (
          <button
            type="button"
            className="edit-message"
            onClick={() => {
              setEditContent(content);
              setIsEditing(true);
            }}
          >
            <Icon name="edit" size={12} />
            Edit message
          </button>
        )}

        {document && (
          <DocumentDetailModal
            open={attachmentModalOpen}
            target={{
              document_id: document.document_id,
              filename: document.filename,
              mime_type: document.mime_type,
              type: document.type,
              content:
                document.content ||
                (fetchedImage?.documentId === document.document_id
                  ? fetchedImage.content
                  : undefined),
            }}
            onClose={() => setAttachmentModalOpen(false)}
            onDeleted={() => {
              if (isImage) {
                setImageLoadFailed(true);
              }
            }}
          />
        )}
      </article>
    );
  }

  return (
    <article className="assistant-message">
      <div className="assistant-heading">
        <span className="assistant-mark">
          <Mark size={20} />
        </span>
        <strong>Axiom</strong>
        <span className="ai-label">AI</span>
      </div>

      <div className="assistant-content">
        <ReactMarkdown
          remarkPlugins={[remarkGfm]}
          rehypePlugins={[rehypeHighlight]}
          components={{
            p: ({ children }) => <p style={{ margin: "0 0 12px 0", lineHeight: 1.6 }}>{children}</p>,
            code({ className, children, ...props }) {
              const match = /language-(\w+)/.exec(className || "");
              return match ? (
                <pre
                  style={{
                    background: "var(--sidebar)",
                    border: "1px solid var(--border)",
                    borderRadius: "8px",
                    padding: "12px",
                    overflowX: "auto",
                    margin: "12px 0",
                  }}
                >
                  <code className={className} {...props}>
                    {children}
                  </code>
                </pre>
              ) : (
                <code
                  style={{
                    background: "var(--surface)",
                    padding: "2px 6px",
                    borderRadius: "4px",
                    fontSize: "0.9em",
                  }}
                  {...props}
                >
                  {children}
                </code>
              );
            },
            ul: ({ children }) => <ul style={{ paddingLeft: "20px", margin: "8px 0", listStyleType: "disc" }}>{children}</ul>,
            ol: ({ children }) => <ol style={{ paddingLeft: "20px", margin: "8px 0", listStyleType: "decimal" }}>{children}</ol>,
            li: ({ children }) => <li style={{ margin: "4px 0" }}>{children}</li>,
            table: ({ children }) => (
              <div className="markdown-table-wrap">
                <table>{children}</table>
              </div>
            ),
          }}
        >
          {content}
        </ReactMarkdown>

        {generatedFile && (() => {
          const genDocMeta = {
            document_id: generatedFile.file_id,
            filename: generatedFile.filename,
            mime_type: generatedFile.mime_type,
            type: generatedFile.type,
          };
          const genTypeLabel = getAttachmentFileType(genDocMeta);
          const genSizeLabel = formatFileSize(generatedFile.size_bytes);
          const activePreview =
            generatedPreview?.fileId === generatedFile.file_id ? generatedPreview : null;
          const genImageSrc = isGeneratedImage
            ? getImageDataUrl(genDocMeta, activePreview?.content, activePreview?.mimeType)
            : null;
          const textSnippet = generatedFile.preview_text || activePreview?.previewText || "";

          return (
            <div className="generated-file-card">
              {isGeneratedImage && !generatedPreviewFailed && (
                <div className="generated-file-image-wrap">
                  {genImageSrc ? (
                    <img
                      src={genImageSrc}
                      alt={generatedFile.filename}
                      className="message-attachment-thumb"
                      onError={() =>
                        setGeneratedPreview((prev) =>
                          prev ? { ...prev, failed: true } : { fileId: generatedFile.file_id, failed: true }
                        )
                      }
                    />
                  ) : isLoadingGeneratedPreview ? (
                    <div className="message-attachment-loading">Loading preview...</div>
                  ) : null}
                </div>
              )}

              <div className="generated-file-header">
                <div className="message-document-icon">
                  <Icon name="file" size={16} />
                </div>
                <div className="message-attachment-info" style={{ flex: 1 }}>
                  <span className="message-attachment-name" title={generatedFile.filename}>
                    {generatedFile.filename}
                  </span>
                  <span className="message-attachment-type">
                    {genTypeLabel}
                    {genSizeLabel ? ` • ${genSizeLabel}` : ""}
                    {" • Edited output"}
                  </span>
                </div>
                <div className="generated-file-actions">
                  {!isGeneratedImage && textSnippet && (
                    <button
                      type="button"
                      className="generated-file-btn secondary"
                      onClick={() => setShowTextPreview((prev) => !prev)}
                    >
                      <Icon name="eye" size={14} />
                      <span>{showTextPreview ? "Hide preview" : "Preview"}</span>
                    </button>
                  )}
                  <button
                    type="button"
                    className="generated-file-btn primary"
                    onClick={handleDownloadGeneratedFile}
                    disabled={isDownloading}
                  >
                    <Icon name="download" size={14} />
                    <span>{isDownloading ? "Downloading..." : "Download"}</span>
                  </button>
                </div>
              </div>

              {!isGeneratedImage && showTextPreview && textSnippet && (
                <pre className="generated-file-text-preview">{textSnippet}</pre>
              )}

              {downloadError && (
                <div className="generated-file-error">{downloadError}</div>
              )}
            </div>
          );
        })()}
      </div>

      <div className="message-actions">
        <button type="button" onClick={handleCopy} title="Copy response">
          <Icon name={copied ? "check" : "copy"} size={14} />
          <span>{copied ? "Copied" : "Copy"}</span>
        </button>
        <button
          type="button"
          onClick={() => regenerateResponse()}
          title="Regenerate response"
        >
          <Icon name="refresh" size={14} />
          <span>Regenerate</span>
        </button>
      </div>
    </article>
  );
}
