import React, { useEffect, useId, useRef, useState } from "react";
import { useDispatch } from "react-redux";
import useAuth from "../../hooks/useAuth";
import { getCart } from "../../redux/slices/cartSlice";
import { getSellerDashboard } from "../../redux/slices/dashboardSlice";
import { getSellerOrders } from "../../redux/slices/orderSlice";
import { getProductsBySeller } from "../../redux/slices/productSlice";
import "./AiChatWidget.css";

const getDefaultAiServiceUrl = () => {
  if (typeof window === "undefined") return "http://127.0.0.1:8000";
  const { protocol, hostname } = window.location;
  const host = hostname === "localhost" ? "127.0.0.1" : hostname;
  return `${protocol}//${host}:8000`;
};

const AI_SERVICE_URL = (
  process.env.REACT_APP_AI_SERVICE_URL || getDefaultAiServiceUrl()
).replace(/\/$/, "");

function displayValue(value) {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function getQuickPrompts(role) {
  if (role === "seller") {
    return [
      "Show my orders",
      "I want to update the order status",
      "Which of my products are out of stock?",
      "Check my prices",
    ];
  }
  if (role === "customer") {
    return [
      "What's in my cart?",
      "Where is my order?",
      "Show dog food without chicken under ₹1500",
    ];
  }
  return [];
}

function getAssistantSubtitle(role, isApproved) {
  if (role === "seller") {
    return isApproved
      ? "Seller Copilot · preview before changes"
      : "Seller account pending approval";
  }
  if (role === "customer") {
    return "Shopping Concierge · approval before cart edits";
  }
  return "Assistant role check";
}

function ApprovalCard({ card, onDecide }) {
  const { operationId, operationType, expiresAt, preview, status, result, items, busy, error } = card;
  const isCartOperation =
    operationType === "cart_fill" ||
    (preview?.changes || []).some((change) => change.field === "cart merge");
  const isFinal = ["committed", "partially_committed", "failed", "rejected", "expired"].includes(
    status
  );
  const disableButtons = busy || isFinal;

  return (
    <div className="tt-ai-approval-card">
      <div className="tt-ai-approval-header">
        <strong>{isCartOperation ? "Cart approval required" : "Approval required"}</strong>
        <span className={`tt-ai-badge tt-ai-badge-${status || "awaiting_approval"}`}>
          {(status || "awaiting_approval").replace(/_/g, " ")}
        </span>
      </div>
      <div className="tt-ai-op-meta">Operation: {operationId}</div>
      {expiresAt && (
        <div className="tt-ai-op-meta">Expires: {new Date(expiresAt).toLocaleString()}</div>
      )}
      <p className="tt-ai-approval-summary">
        {preview?.summary || "Review the exact server-side preview before deciding."}
      </p>

      {Array.isArray(preview?.warnings) && preview.warnings.length > 0 && (
        <div className="tt-ai-warnings">
          {preview.warnings.map((warning, idx) => (
            <div key={idx}>{warning}</div>
          ))}
        </div>
      )}

      {Array.isArray(preview?.changes) && preview.changes.length > 0 && (
        <div className="tt-ai-table-wrap">
          <table className="tt-ai-table">
            <thead>
              {isCartOperation ? (
                <tr>
                  <th>Product</th>
                  <th>Now</th>
                  <th>Add</th>
                  <th>Final</th>
                  <th>Unit ₹</th>
                  <th>Line ₹</th>
                  <th>Stock left</th>
                </tr>
              ) : (
                <tr>
                  <th>Product</th>
                  <th>Field</th>
                  <th>Before</th>
                  <th>After</th>
                </tr>
              )}
            </thead>
            <tbody>
              {preview.changes.map((change, idx) => {
                const target = change.target_name || change.target_id || "New product";
                if (isCartOperation) {
                  const before = change.old_value || {};
                  const after = change.new_value || {};
                  return (
                    <tr key={idx}>
                      <td>{target}</td>
                      <td>{displayValue(before.cart_quantity)}</td>
                      <td>+{displayValue(after.delta_quantity)}</td>
                      <td>{displayValue(after.cart_quantity)}</td>
                      <td>{displayValue(after.unit_price)}</td>
                      <td>{displayValue(after.added_line_subtotal)}</td>
                      <td>{displayValue(after.remaining_stock)}</td>
                    </tr>
                  );
                }
                return (
                  <tr key={idx}>
                    <td>{target}</td>
                    <td>{displayValue(change.field)}</td>
                    <td>{displayValue(change.old_value)}</td>
                    <td>{displayValue(change.new_value)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {!isFinal && (
        <div className="tt-ai-approval-actions">
          <button
            type="button"
            className="tt-ai-btn tt-ai-btn-primary"
            disabled={disableButtons}
            onClick={() => onDecide(operationId, "approve")}
          >
            {busy ? "Working…" : isCartOperation ? "Approve cart additions" : "Approve preview"}
          </button>
          <button
            type="button"
            className="tt-ai-btn tt-ai-btn-secondary"
            disabled={disableButtons}
            onClick={() => onDecide(operationId, "reject")}
          >
            Reject
          </button>
        </div>
      )}

      {error && <div className="tt-ai-op-result tt-ai-op-error">{error}</div>}

      {result && (
        <div
          className={`tt-ai-op-result ${
            status === "committed"
              ? "tt-ai-op-ok"
              : status === "rejected" || status === "partially_committed"
              ? "tt-ai-op-info"
              : "tt-ai-op-error"
          }`}
        >
          <div>{result.message || `Status: ${status}`}</div>
          {Array.isArray(items) && items.length > 0 && (
            <ul className="tt-ai-item-results">
              {items.map((item, idx) => {
                const createdId = item.result?.created_product_id
                  ? ` — created ${item.result.created_product_id}`
                  : "";
                const detail = item.error ? ` — ${item.error}` : createdId;
                return (
                  <li key={idx}>
                    {item.target_id}: {item.status}
                    {detail}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

const AiChatWidget = () => {
  const { user, isAuthenticated } = useAuth();
  const dispatch = useDispatch();

  const titleId = useId();
  const inputId = useId();
  const dialogRef = useRef(null);
  const logRef = useRef(null);
  const formRef = useRef(null);
  const inputRef = useRef(null);

  const [isOpen, setIsOpen] = useState(false);
  const [threadId, setThreadId] = useState(null);
  const [messages, setMessages] = useState([]);
  const [draft, setDraft] = useState("");
  const [isStreaming, setIsStreaming] = useState(false);
  const [statusText, setStatusText] = useState("");
  const [statusKind, setStatusKind] = useState("info");
  const [assistantMeta, setAssistantMeta] = useState("");

  // Reset conversation state when user changes or logs out.
  useEffect(() => {
    setThreadId(null);
    setMessages([]);
    setDraft("");
    setStatusText("");
    setAssistantMeta("");
  }, [user?._id, user?.id, isAuthenticated]);

  // Keep native non-modal <dialog> synchronized without blocking page interaction.
  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (isOpen && !dialog.open) {
      dialog.show();
      inputRef.current?.focus();
    } else if (!isOpen && dialog.open) {
      dialog.close();
    }
  }, [isOpen]);

  // Auto-scroll message feed on new tokens/cards.
  useEffect(() => {
    if (logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight;
    }
  }, [messages, isOpen]);

  if (!isAuthenticated || !user) return null;

  const quickPrompts = getQuickPrompts(user.role);
  const subtitle = getAssistantSubtitle(user.role, user.isApproved !== false);

  const appendMessage = (msg) => {
    const id = `m_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    setMessages((prev) => [...prev, { id, ...msg }]);
    return id;
  };

  const updateMessage = (id, updater) => {
    setMessages((prev) => prev.map((m) => (m.id === id ? updater(m) : m)));
  };

  const handleNewThread = () => {
    setThreadId(null);
    setMessages([]);
    setAssistantMeta("");
    setStatusKind("info");
    setStatusText("Started a new conversation.");
  };

  const parseErrorResponse = async (response) => {
    try {
      const data = await response.json();
      return data.message || `Request failed (HTTP ${response.status})`;
    } catch (_) {
      return `Request failed (HTTP ${response.status})`;
    }
  };

  const handleStreamEvent = (event, assistantMsgId) => {
    if (event.type === "meta") {
      setThreadId(event.thread_id);
      setAssistantMeta(`${event.assistant} · ${event.role}`);
      return;
    }
    if (event.type === "token") {
      const chunk = event.content || "";
      updateMessage(assistantMsgId, (m) => ({
        ...m,
        text: (m.text || "") + chunk,
      }));
      return;
    }
    if (event.type === "clarification_required") {
      if (Array.isArray(event.options) && event.options.length > 0) {
        updateMessage(assistantMsgId, (m) => ({
          ...m,
          options: event.options,
          optionsUsed: false,
        }));
      }
      setStatusKind("info");
      setStatusText(
        Array.isArray(event.options) && event.options.length > 0
          ? "Choose an option below."
          : event.question || "Please clarify your request."
      );
      return;
    }
    if (event.type === "approval_required") {
      appendMessage({
        kind: "approval",
        operationId: event.operation_id || "",
        operationType: event.operation?.operation_type || "",
        expiresAt: event.operation?.expires_at || "",
        preview: event.preview || {},
        status: event.operation?.status || "awaiting_approval",
        result: null,
        items: [],
        busy: false,
        error: "",
      });
      setStatusKind("info");
      setStatusText("Approval required — review the preview before deciding.");
      return;
    }
    if (event.type === "operation_status") {
      appendMessage({
        kind: "system",
        text: `Operation ${event.operation_id || ""} status: ${event.status || "unknown"}.`,
      });
      return;
    }
    if (event.type === "done") {
      setStatusKind("ok");
      setStatusText("");
      return;
    }
    if (event.type === "error") {
      setStatusKind("error");
      setStatusText(event.message || "Stream error.");
    }
  };

  const sendMessage = async (rawText) => {
    const message = rawText.trim();
    if (!message || isStreaming) return;

    const token = localStorage.getItem("token");
    if (!token) {
      setStatusKind("error");
      setStatusText("Please sign in again to use the assistant.");
      return;
    }

    setIsStreaming(true);
    setDraft("");
    setStatusKind("info");
    setStatusText("Thinking…");

    appendMessage({ kind: "user", text: message });
    const assistantMsgId = appendMessage({ kind: "assistant", text: "" });

    try {
      const response = await fetch(`${AI_SERVICE_URL}/v1/chat/stream`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
          Accept: "application/x-ndjson",
        },
        body: JSON.stringify({ thread_id: threadId, message }),
      });

      if (!response.ok) {
        const msg = await parseErrorResponse(response);
        updateMessage(assistantMsgId, (m) => ({ ...m, kind: "error", text: msg }));
        setStatusKind("error");
        setStatusText(msg);
        return;
      }

      if (!response.body) {
        throw new Error("Streaming is not supported in this browser.");
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        buffer += decoder.decode(value || new Uint8Array(), { stream: !done });

        let newlineIndex = buffer.indexOf("\n");
        while (newlineIndex >= 0) {
          const line = buffer.slice(0, newlineIndex).trim();
          buffer = buffer.slice(newlineIndex + 1);
          if (line) {
            handleStreamEvent(JSON.parse(line), assistantMsgId);
          }
          newlineIndex = buffer.indexOf("\n");
        }

        if (done) break;
      }

      const finalLine = buffer.trim();
      if (finalLine) {
        handleStreamEvent(JSON.parse(finalLine), assistantMsgId);
      }

      // Drop empty assistant placeholder if only an error/approval was emitted.
      setMessages((prev) =>
        prev.filter((m) => !(m.id === assistantMsgId && m.kind === "assistant" && !m.text))
      );
    } catch (error) {
      const msg =
        error?.message || "Could not reach the AI service. Ensure it is running on port 8000.";
      updateMessage(assistantMsgId, (m) => ({
        ...m,
        kind: "error",
        text: m.text || msg,
      }));
      setStatusKind("error");
      setStatusText(msg);
    } finally {
      setIsStreaming(false);
    }
  };

  const handleSubmit = (event) => {
    event.preventDefault();
    sendMessage(draft);
  };

  const handleKeyDown = (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      // IME-safe guard (includes Safari keyCode 229 fallback).
      if (event.isComposing || event.keyCode === 229) {
        return;
      }
      formRef.current?.requestSubmit();
    }
  };

  const handleDecideOperation = async (operationId, decision) => {
    const token = localStorage.getItem("token");
    if (!token) {
      setStatusKind("error");
      setStatusText("Please sign in again before approving or rejecting.");
      return;
    }

    setMessages((prev) =>
      prev.map((m) =>
        m.kind === "approval" && m.operationId === operationId
          ? { ...m, busy: true, error: "" }
          : m
      )
    );

    try {
      const response = await fetch(`${AI_SERVICE_URL}/v1/operations/${operationId}/${decision}`, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "application/json",
        },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(data.message || `HTTP ${response.status}`);
      }

      const op = data.operation || {};
      const nextStatus = op.status || decision;
      setMessages((prev) =>
        prev.map((m) =>
          m.kind === "approval" && m.operationId === operationId
            ? {
                ...m,
                busy: false,
                status: nextStatus,
                result: op.result || { message: `Operation status: ${nextStatus}` },
                items: Array.isArray(data.items) ? data.items : [],
              }
            : m
        )
      );

      // Sync live Redux state immediately after approved writes.
      if (
        decision === "approve" &&
        (nextStatus === "committed" || nextStatus === "partially_committed")
      ) {
        if (op.operation_type === "cart_fill") {
          dispatch(getCart());
        } else if (op.operation_type?.startsWith("seller_")) {
          const sellerId = user?._id || user?.id;
          if (sellerId) dispatch(getProductsBySeller(sellerId));
          dispatch(getSellerOrders());
          dispatch(getSellerDashboard());
        }
      }

      setStatusKind(
        nextStatus === "committed" || nextStatus === "rejected" ? "ok" : "info"
      );
      setStatusText(`Operation ${nextStatus.replace(/_/g, " ")}.`);
    } catch (error) {
      setMessages((prev) =>
        prev.map((m) =>
          m.kind === "approval" && m.operationId === operationId
            ? {
                ...m,
                busy: false,
                error: `${decision === "approve" ? "Approval" : "Rejection"} failed: ${error.message}`,
              }
            : m
        )
      );
      setStatusKind("error");
      setStatusText(error.message);
    }
  };

  return (
    <div className="tt-ai-widget-root">
      <dialog
        ref={dialogRef}
        className="tt-ai-panel"
        aria-labelledby={titleId}
        onClose={() => setIsOpen(false)}
      >
        <div className="tt-ai-header">
          <div className="tt-ai-header-brand">
            <span className="tt-ai-avatar" aria-hidden="true">🐾</span>
            <div className="tt-ai-header-text">
              <h2 id={titleId} className="tt-ai-title">
                Tail Treasures AI
              </h2>
              <div className="tt-ai-subtitle">{assistantMeta || subtitle}</div>
            </div>
          </div>
          <div className="tt-ai-header-actions">
            <button
              type="button"
              className="tt-ai-icon-btn"
              onClick={handleNewThread}
              title="Start new conversation"
              aria-label="Start new conversation"
            >
              New
            </button>
            <button
              type="button"
              className="tt-ai-icon-btn tt-ai-close-btn"
              onClick={() => setIsOpen(false)}
              title="Close assistant"
              aria-label="Close AI assistant"
            >
              ✕
            </button>
          </div>
        </div>

        <div ref={logRef} className="tt-ai-messages" aria-live="polite">
          {messages.length === 0 && (
            <div className="tt-ai-welcome">
              <p>
                {user.role === "seller"
                  ? "Manage your inventory, prices, sales, new listings, and received orders. Every change shows a preview first."
                  : user.role === "customer"
                  ? "Search pet products, check allergies & budget, propose cart additions, or check order status."
                  : "Ask a question to check assistant availability for your account role."}
              </p>
              {quickPrompts.length > 0 && (
                <div className="tt-ai-quick-prompts">
                  {quickPrompts.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      className="tt-ai-chip"
                      disabled={isStreaming}
                      onClick={() => sendMessage(prompt)}
                    >
                      {prompt}
                    </button>
                  ))}
                </div>
              )}
            </div>
          )}

          {messages.map((msg) => {
            if (msg.kind === "approval") {
              return (
                <ApprovalCard
                  key={msg.id}
                  card={msg}
                  onDecide={handleDecideOperation}
                />
              );
            }
            return (
              <div key={msg.id} className={`tt-ai-msg tt-ai-msg-${msg.kind}`}>
                <div>{msg.text}</div>
                {Array.isArray(msg.options) && msg.options.length > 0 && (
                  <div className="tt-ai-option-group">
                    {msg.options.map((opt, idx) => (
                      <button
                        key={`${opt.value}-${idx}`}
                        type="button"
                        className={`tt-ai-option-btn tt-ai-option-${opt.variant || "secondary"}`}
                        disabled={isStreaming || msg.optionsUsed}
                        onClick={() => {
                          updateMessage(msg.id, (m) => ({ ...m, optionsUsed: true }));
                          sendMessage(opt.value);
                        }}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>

        {statusText && (
          <div className={`tt-ai-status tt-ai-status-${statusKind}`} role="status">
            {statusText}
          </div>
        )}

        <form ref={formRef} className="tt-ai-composer" onSubmit={handleSubmit}>
          <label htmlFor={inputId} className="tt-ai-sr-only">
            Message Tail Treasures AI
          </label>
          <textarea
            ref={inputRef}
            id={inputId}
            className="tt-ai-input"
            rows={2}
            value={draft}
            disabled={isStreaming}
            placeholder={
              user.role === "seller"
                ? "Ask about stock, prices, or listings…"
                : "Ask about products, allergies, cart, or orders…"
            }
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={handleKeyDown}
          />
          <button
            type="submit"
            className="tt-ai-send-btn"
            disabled={isStreaming || !draft.trim()}
          >
            {isStreaming ? "…" : "Send"}
          </button>
        </form>
      </dialog>

      <button
        type="button"
        className="tt-ai-launcher"
        aria-expanded={isOpen}
        aria-label={isOpen ? "Close AI assistant" : "Open AI assistant"}
        onClick={() => setIsOpen((prev) => !prev)}
      >
        <span aria-hidden="true" className="tt-ai-launcher-icon">
          {isOpen ? "✕" : "✨"}
        </span>
        <span className="tt-ai-launcher-label">AI Assistant</span>
      </button>
    </div>
  );
};

export default AiChatWidget;
