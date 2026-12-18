import { getToken, getAuthHeaders, throwIfUnauthorized } from "../utils/token";

const API_URL =
  process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000";

export async function sendMessage(
  conversation_id: string | null,
  message: string,
  document_id?: string
) {
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const body: Record<string, string | null | undefined> = {
    conversation_id,
    message,
    timezone,
  };
  if (document_id) body.document_id = document_id;

  const response = await fetch(`${API_URL}/chat`, {
    method: "POST",
    headers: getAuthHeaders("application/json"),
    body: JSON.stringify(body),
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to communicate with Axiom backend");
  }

  return response.json();
}

export async function createNewConversation(title: string = "New Chat") {
  const response = await fetch(`${API_URL}/conversation/new`, {
    method: "POST",
    headers: getAuthHeaders("application/json"),
    body: JSON.stringify({ title }),
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to create conversation");
  }

  return response.json();
}

export async function getUserConversations() {
  const response = await fetch(`${API_URL}/conversations`, {
    headers: getAuthHeaders(),
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to fetch conversations");
  }

  return response.json();
}

export async function getConversation(conversation_id: string) {
  const url = `${API_URL}/conversation/${conversation_id}`;
  const response = await fetch(url, {
    headers: getAuthHeaders(),
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to fetch conversation");
  }

  return response.json();
}

export async function renameConversationApi(
  conversation_id: string,
  title: string
) {
  const response = await fetch(`${API_URL}/conversation/${conversation_id}`, {
    method: "PATCH",
    headers: getAuthHeaders("application/json"),
    body: JSON.stringify({ title }),
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to rename conversation");
  }

  return response.json();
}

export async function deleteConversationApi(conversation_id: string) {
  const url = `${API_URL}/conversation/${conversation_id}`;
  const response = await fetch(url, {
    method: "DELETE",
    headers: getAuthHeaders(),
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to delete conversation");
  }

  return response.json();
}

export async function getChatHistory() {
  return getUserConversations();
}

export async function editMessageApi(
  conversation_id: string,
  message_index: number,
  new_content: string
) {
  const response = await fetch(
    `${API_URL}/conversation/${conversation_id}/message`,
    {
      method: "PATCH",
      headers: getAuthHeaders("application/json"),
      body: JSON.stringify({
        message_index,
        new_content,
      }),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || "Failed to edit message");
  }

  return response.json();
}

export interface SourceConversation {
  conversation_id: string;
  title: string;
}

export interface LibraryDocument {
  document_id: string;
  filename: string;
  type: "image" | "text" | string;
  file_type: string;
  mime_type?: string;
  size_bytes?: number;
  created_at?: string | null;
  source_conversation?: SourceConversation | null;
}

export interface LibraryDocumentPreview extends LibraryDocument {
  content?: string; // base64 for images
  preview_text?: string; // extracted text for documents
  preview_truncated?: boolean;
  total_characters?: number;
  has_exact_original?: boolean;
}

export async function uploadDocumentApi(
  file: File,
  conversationId?: string | null
) {
  const formData = new FormData();
  formData.append("file", file);
  if (conversationId) {
    formData.append("conversation_id", conversationId);
  }

  const response = await fetch(`${API_URL}/documents/upload`, {
    method: "POST",
    headers: getAuthHeaders(), // Do not set Content-Type, fetch sets it with boundary
    body: formData,
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    const errorData = await response.json().catch(() => ({}));
    throw new Error(errorData.detail || "Failed to upload document");
  }

  return response.json();
}

const documentPreviewCache = new Map<
  string,
  {
    document_id: string;
    filename: string;
    type: string;
    mime_type?: string;
    content?: string;
  }
>();

const documentDetailCache = new Map<string, LibraryDocumentPreview>();

export function invalidateDocumentCache(documentId: string) {
  const suffix = `:${documentId}`;
  for (const key of Array.from(documentPreviewCache.keys())) {
    if (key.endsWith(suffix)) {
      documentPreviewCache.delete(key);
    }
  }
  for (const key of Array.from(documentDetailCache.keys())) {
    if (key.endsWith(suffix)) {
      documentDetailCache.delete(key);
    }
  }
}

export async function getDocumentPreviewApi(documentId: string) {
  const token = getToken();
  const cacheKey = `${token || "anon"}:${documentId}`;
  const cached = documentPreviewCache.get(cacheKey);
  if (cached) {
    return cached;
  }

  const response = await fetch(
    `${API_URL}/documents/${encodeURIComponent(documentId)}`,
    {
      headers: getAuthHeaders(),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    const error = new Error(err.detail || "Failed to fetch document preview") as Error & {
      status?: number;
    };
    error.status = response.status;
    throw error;
  }

  const data = await response.json();
  if (data?.content) {
    documentPreviewCache.set(cacheKey, data);
  }
  return data;
}

export async function getLibraryDocumentsApi(params?: {
  q?: string;
  type?: "image" | "text" | "";
  file_type?: string;
}): Promise<LibraryDocument[]> {
  const searchParams = new URLSearchParams();
  if (params?.q?.trim()) searchParams.set("q", params.q.trim());
  if (params?.type) searchParams.set("type", params.type);
  if (params?.file_type) searchParams.set("file_type", params.file_type);

  const query = searchParams.toString();
  const url = query ? `${API_URL}/documents?${query}` : `${API_URL}/documents`;
  const response = await fetch(url, {
    headers: getAuthHeaders(),
  });

  throwIfUnauthorized(response);
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || "Failed to fetch library files");
  }

  return response.json();
}

export async function getLibraryDocumentPreviewApi(
  documentId: string
): Promise<LibraryDocumentPreview> {
  const token = getToken();
  const cacheKey = `${token || "anon"}:${documentId}`;
  const cached = documentDetailCache.get(cacheKey);
  if (cached) {
    return cached;
  }

  const response = await fetch(
    `${API_URL}/documents/${encodeURIComponent(documentId)}/preview`,
    {
      headers: getAuthHeaders(),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    const error = new Error(err.detail || "Failed to load file details") as Error & {
      status?: number;
    };
    error.status = response.status;
    throw error;
  }

  const data: LibraryDocumentPreview = await response.json();
  documentDetailCache.set(cacheKey, data);
  return data;
}

function parseDownloadFilename(
  headerValue: string | null,
  fallback: string
): string {
  if (!headerValue) return fallback;
  const match = /filename="([^"]+)"/i.exec(headerValue);
  return match?.[1] || fallback;
}

export async function downloadDocumentApi(
  documentId: string,
  filename: string
): Promise<void> {
  const response = await fetch(
    `${API_URL}/documents/${encodeURIComponent(documentId)}/download`,
    {
      headers: getAuthHeaders(),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || "Failed to download original file");
  }

  const resolvedFilename = parseDownloadFilename(
    response.headers.get("Content-Disposition"),
    filename || "uploaded_file"
  );
  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  try {
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = resolvedFilename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

export async function openDocumentOriginalApi(
  documentId: string,
  filename: string
): Promise<void> {
  const response = await fetch(
    `${API_URL}/documents/${encodeURIComponent(documentId)}/download?inline=true`,
    {
      headers: getAuthHeaders(),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || "Failed to open original file");
  }

  const resolvedFilename = parseDownloadFilename(
    response.headers.get("Content-Disposition"),
    filename || "uploaded_file"
  );
  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  const opened = window.open(objectUrl, "_blank", "noopener,noreferrer");
  if (!opened) {
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = resolvedFilename;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(objectUrl);
  } else {
    setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
  }
}

export async function deleteDocumentApi(documentId: string): Promise<void> {
  const response = await fetch(
    `${API_URL}/documents/${encodeURIComponent(documentId)}`,
    {
      method: "DELETE",
      headers: getAuthHeaders(),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || "Failed to delete file");
  }

  invalidateDocumentCache(documentId);
}

const generatedPreviewCache = new Map<
  string,
  {
    file_id: string;
    filename: string;
    type: string;
    mime_type?: string;
    size_bytes?: number;
    content?: string;
    preview_text?: string;
  }
>();

export async function getGeneratedFilePreviewApi(fileId: string) {
  const token = getToken();
  const cacheKey = `${token || "anon"}:${fileId}`;
  const cached = generatedPreviewCache.get(cacheKey);
  if (cached) {
    return cached;
  }

  const response = await fetch(
    `${API_URL}/documents/generated/${encodeURIComponent(fileId)}/preview`,
    {
      headers: getAuthHeaders(),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to fetch generated file preview");
  }

  const data = await response.json();
  if (data?.content || data?.preview_text) {
    generatedPreviewCache.set(cacheKey, data);
  }
  return data;
}

export async function downloadGeneratedFileApi(
  fileId: string,
  filename: string
): Promise<void> {
  const response = await fetch(
    `${API_URL}/documents/generated/${encodeURIComponent(fileId)}/download`,
    {
      headers: getAuthHeaders(),
    }
  );

  throwIfUnauthorized(response);
  if (!response.ok) {
    throw new Error("Failed to download generated file");
  }

  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  try {
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = filename || "edited_file";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}
