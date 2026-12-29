/**
 * AI Overtake - Chrome Extension Background Service Worker
 * Manages persistent WebSocket connection to Python agent (computer_worker / web_layer_perser),
 * implements keep-alive loop, and routes JSON-RPC actions to tabs and content scripts.
 */

const DEFAULT_WS_URL = "ws://127.0.0.1:8765";
const RECONNECT_INTERVAL_MS = 2500;
const HEARTBEAT_INTERVAL_MS = 15000;

let socket = null;
let isConnecting = false;
let heartbeatTimer = null;
let currentWsUrl = DEFAULT_WS_URL;
let connectionState = "DISCONNECTED"; // "CONNECTED" | "CONNECTING" | "DISCONNECTED"
let lastActiveTabId = null;

// Track tabs with an attached chrome.debugger session for trusted (isTrusted: true) clicks
const attachedTabs = new Set();

async function ensureDebuggerAttached(tabId) {
  if (attachedTabs.has(tabId)) return true;
  try {
    await chrome.debugger.attach({ tabId }, "1.3");
    attachedTabs.add(tabId);
    return true;
  } catch (err) {
    const msg = String(err.message || err);
    if (msg.includes("Another debugger")) {
      return false; // DevTools is open on this tab
    }
    if (msg.includes("Already attached")) {
      attachedTabs.add(tabId);
      return true;
    }
    console.warn("[Bridge Background] debugger.attach failed:", err);
    return false;
  }
}

async function detachDebugger(tabId) {
  if (!attachedTabs.has(tabId)) return;
  try {
    await chrome.debugger.detach({ tabId });
  } catch (_) {}
  attachedTabs.delete(tabId);
}

chrome.debugger.onDetach.addListener((source) => {
  if (source.tabId) attachedTabs.delete(source.tabId);
});

async function dispatchTrustedClick(tabId, x, y, clickCount = 1) {
  const attached = await ensureDebuggerAttached(tabId);
  if (!attached) return false;
  await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", {
    type: "mousePressed",
    x,
    y,
    button: "left",
    clickCount
  });
  await chrome.debugger.sendCommand({ tabId }, "Input.dispatchMouseEvent", {
    type: "mouseReleased",
    x,
    y,
    button: "left",
    clickCount
  });
  return true;
}

// Initialize stored URL or set default and connect immediately
function initAndConnect() {
  chrome.storage.local.get(["wsUrl"], (res) => {
    if (res && res.wsUrl) {
      currentWsUrl = res.wsUrl;
    }
    connectWebSocket();
  });
}

initAndConnect();

// Ensure periodic alarm exists so MV3 service worker wakes up to reconnect if Python starts later
chrome.alarms.get("keepAliveReconnect", (alarm) => {
  if (!alarm) {
    chrome.alarms.create("keepAliveReconnect", { periodInMinutes: 0.5 });
  }
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "keepAliveReconnect") {
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      initAndConnect();
    } else {
      // Keep-alive ping on alarm too
      sendToPython({ action: "PING", timestamp: Date.now() });
    }
  }
});

// Wake up & connect immediately on Chrome startup, install, window focus, or tab switches
chrome.runtime.onStartup.addListener(() => {
  console.log("[Bridge Background] Chrome startup detected — connecting WebSocket...");
  initAndConnect();
});

chrome.runtime.onInstalled.addListener(() => {
  console.log("[Bridge Background] Extension installed/updated — connecting WebSocket...");
  chrome.alarms.create("keepAliveReconnect", { periodInMinutes: 0.5 });
  initAndConnect();
});

chrome.windows.onFocusChanged.addListener((windowId) => {
  if (windowId !== chrome.windows.WINDOW_ID_NONE) {
    if (!socket || socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
      initAndConnect();
    }
  }
});

chrome.tabs.onActivated.addListener((info) => {
  if (info && info.tabId) {
    lastActiveTabId = info.tabId;
  }
  if (!socket || socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
    initAndConnect();
  }
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (changeInfo.status === "complete") {
    if (!socket || socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
      initAndConnect();
    }
  }
});

// Watch for setting updates from popup
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.wsUrl) {
    currentWsUrl = changes.wsUrl.newValue;
    console.log(`[Bridge Background] WS URL updated to: ${currentWsUrl}`);
    reconnectWebSocket();
  }
});

/**
 * Connect to Python local WebSocket server
 */
function connectWebSocket() {
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    return;
  }

  isConnecting = true;
  setConnectionState("CONNECTING");
  console.log(`[Bridge Background] Connecting to Python server at ${currentWsUrl}...`);

  try {
    socket = new WebSocket(currentWsUrl);
  } catch (err) {
    console.warn("[Bridge Background] WebSocket instantiation error:", err);
    scheduleReconnect();
    return;
  }

  socket.onopen = () => {
    isConnecting = false;
    setConnectionState("CONNECTED");
    console.log("[Bridge Background] WebSocket connected to Python agent!");
    
    // Broadcast initial ready frame
    sendToPython({
      type: "EVENT",
      event: "CLIENT_READY",
      timestamp: Date.now(),
      agent: "AI-Overtake-Chrome-Bridge-v1.0"
    });

    startHeartbeat();
  };

  socket.onmessage = async (event) => {
    try {
      const message = JSON.parse(event.data);
      console.log("[Bridge Background] Received message from Python:", message);
      await handleIncomingPythonMessage(message);
    } catch (err) {
      console.error("[Bridge Background] Failed to parse message from Python:", event.data, err);
      sendToPython({
        status: "error",
        error: "INVALID_JSON",
        details: err.message
      });
    }
  };

  socket.onclose = (event) => {
    isConnecting = false;
    setConnectionState("DISCONNECTED");
    stopHeartbeat();
    console.warn(`[Bridge Background] WebSocket closed (code: ${event.code}, reason: ${event.reason || "none"}). Reconnecting...`);
    scheduleReconnect();
  };

  socket.onerror = (err) => {
    console.warn("[Bridge Background] WebSocket error occurred:", err);
    // onclose will be triggered automatically
  };
}

/**
 * Schedule reconnect with backoff
 */
let reconnectTimeout = null;
function scheduleReconnect() {
  if (reconnectTimeout) clearTimeout(reconnectTimeout);
  reconnectTimeout = setTimeout(() => {
    connectWebSocket();
  }, RECONNECT_INTERVAL_MS);
}

function reconnectWebSocket() {
  if (socket) {
    try {
      socket.close();
    } catch (e) {}
    socket = null;
  }
  connectWebSocket();
}

/**
 * Update connection state badge & notify extension views
 */
function setConnectionState(state) {
  connectionState = state;
  const badgeConfig = {
    CONNECTED: { text: "ON", color: "#10B981" },     // Emerald green
    CONNECTING: { text: "...", color: "#F59E0B" },    // Amber
    DISCONNECTED: { text: "OFF", color: "#EF4444" }  // Red
  };
  const config = badgeConfig[state] || { text: "", color: "#6B7280" };

  chrome.action.setBadgeText({ text: config.text });
  chrome.action.setBadgeBackgroundColor({ color: config.color });

  // Inform popup if active
  chrome.runtime.sendMessage({
    type: "CONNECTION_STATE_CHANGED",
    state: connectionState,
    wsUrl: currentWsUrl
  }).catch(() => {
    // Popup might be closed, harmless
  });
}

/**
 * Keep-alive heartbeat loop
 * Prevents MV3 service worker from idling during agent tasks
 */
function startHeartbeat() {
  stopHeartbeat();
  heartbeatTimer = setInterval(() => {
    // 1. Send WebSocket ping frame to Python
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ action: "PING", timestamp: Date.now() }));
    }
    // 2. Query lightweight Chrome API to keep worker thread active
    chrome.runtime.getPlatformInfo(() => {
      /* keeps worker alive */
    });
  }, HEARTBEAT_INTERVAL_MS);
}

function stopHeartbeat() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
}

/**
 * Send JSON message to Python
 */
function sendToPython(data) {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(data));
    return true;
  }
  console.warn("[Bridge Background] Cannot send message, WebSocket not open:", data);
  return false;
}

/**
 * Helper: Find currently active tab
 */
async function getActiveTab() {
  try {
    let tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (!tabs || tabs.length === 0) {
      tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    }
    if (!tabs || tabs.length === 0) {
      tabs = await chrome.tabs.query({ active: true });
    }
    return tabs && tabs.length > 0 ? tabs[0] : null;
  } catch (err) {
    console.error("[Bridge Background] Error fetching active tab:", err);
    return null;
  }
}

/**
 * Check if URL is a restricted internal browser page where content scripts cannot run
 */
function isRestrictedUrl(url) {
  if (!url) return true;
  const restrictedPrefixes = [
    "chrome://",
    "chrome-extension://",
    "edge://",
    "about:",
    "devtools://",
    "view-source:",
    "https://chrome.google.com/webstore",
    "https://chromewebstore.google.com"
  ];
  return restrictedPrefixes.some((prefix) => url.startsWith(prefix));
}

function withTimeout(promise, ms, label = "operation") {
  let timer;
  return Promise.race([
    promise.finally(() => clearTimeout(timer)),
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${label} timed out after ${ms}ms`)), ms);
    })
  ]);
}

/**
 * Ensure content script is injected into tab
 */
async function ensureContentScriptInjected(tabId, tabUrl = null) {
  try {
    if (tabUrl === null) {
      const tab = await chrome.tabs.get(tabId);
      tabUrl = tab ? tab.url : "";
    }
    if (isRestrictedUrl(tabUrl)) {
      return false;
    }
  } catch (e) {
    return false;
  }

  try {
    const ping = await withTimeout(
      chrome.tabs.sendMessage(tabId, { action: "PING_CONTENT" }),
      500,
      "PING_CONTENT"
    );
    if (ping && ping.status === "pong") {
      return true;
    }
  } catch (e) {
    // Script not present, dynamically inject immediately (do not wait for document_idle)
    try {
      await withTimeout(
        chrome.scripting.executeScript({
          target: { tabId },
          files: ["content.js"],
          injectImmediately: true
        }),
        2000,
        "executeScript"
      );
      chrome.scripting.insertCSS({
        target: { tabId },
        files: ["content.css"]
      }).catch(() => {});
      await new Promise((r) => setTimeout(r, 60));
      return true;
    } catch (injectErr) {
      console.warn(`[Bridge Background] Could not inject into tab ${tabId}:`, injectErr);
      return false;
    }
  }
  return true;
}

/**
 * Handle incoming Python JSON RPC commands
 */
async function handleIncomingPythonMessage(message) {
  const action = message.action;
  const requestId = message.requestId || message.id || null;

  switch (action) {
    case "PING": {
      sendToPython({
        action: "PONG",
        requestId,
        timestamp: Date.now()
      });
      break;
    }

    case "GET_TABS": {
      try {
        const allTabs = await chrome.tabs.query({});
        const tabList = allTabs.map((t) => ({
          id: t.id,
          windowId: t.windowId,
          title: t.title,
          url: t.url,
          active: t.active,
          favIconUrl: t.favIconUrl || ""
        }));
        sendToPython({
          action: "GET_TABS",
          requestId,
          status: "success",
          tabs: tabList
        });
      } catch (err) {
        sendToPython({
          action: "GET_TABS",
          requestId,
          status: "error",
          error: err.message
        });
      }
      break;
    }

    case "SWITCH_TAB": {
      const tabId = message.tabId || message.tab_id;
      if (!tabId) {
        sendToPython({
          action: "SWITCH_TAB",
          requestId,
          status: "error",
          error: "Missing 'tabId' argument."
        });
        return;
      }

      try {
        const updatedTab = await chrome.tabs.update(tabId, { active: true });
        if (updatedTab.windowId) {
          await chrome.windows.update(updatedTab.windowId, { focused: true });
        }
        sendToPython({
          action: "SWITCH_TAB",
          requestId,
          status: "success",
          tabId: updatedTab.id,
          title: updatedTab.title,
          url: updatedTab.url
        });
      } catch (err) {
        sendToPython({
          action: "SWITCH_TAB",
          requestId,
          status: "error",
          error: err.message
        });
      }
      break;
    }

    case "NAVIGATE": {
      const url = message.url;
      let tabId = message.tabId || message.tab_id;

      if (!url) {
        sendToPython({
          action: "NAVIGATE",
          requestId,
          status: "error",
          error: "Missing 'url' argument."
        });
        return;
      }

      try {
        if (!tabId) {
          const activeTab = await getActiveTab();
          tabId = activeTab ? activeTab.id : null;
        }

        let updatedTab;
        if (tabId) {
          updatedTab = await chrome.tabs.update(tabId, { url });
        } else {
          updatedTab = await chrome.tabs.create({ url });
        }

        sendToPython({
          action: "NAVIGATE",
          requestId,
          status: "success",
          tabId: updatedTab.id,
          url: updatedTab.url
        });
      } catch (err) {
        sendToPython({
          action: "NAVIGATE",
          requestId,
          status: "error",
          error: err.message
        });
      }
      break;
    }

    case "SCAN_VIEWPORT": {
      try {
        const includeTabs = !(message.options && message.options.include_tabs === false);
        const activeTab = await getActiveTab();

        if (!activeTab || !activeTab.id) {
          sendToPython({
            action: "SCAN_VIEWPORT",
            requestId,
            status: "error",
            error: "No active Chrome tab found in focused window."
          });
          return;
        }

        lastActiveTabId = activeTab.id;

        // Only query/serialize all tabs when requested
        let tabsSummary;
        if (includeTabs) {
          const allTabs = await chrome.tabs.query({});
          tabsSummary = allTabs.map((t) => ({
            id: t.id,
            title: t.title,
            url: t.url,
            active: t.id === activeTab.id
          }));
        }

        // Ensure content script is ready (will be false on chrome://newtab, chrome://settings, etc.)
        const injected = await ensureContentScriptInjected(activeTab.id, activeTab.url);
        if (!injected) {
          const restrictedPayload = {
            action: "SCAN_VIEWPORT",
            requestId,
            status: "success",
            restricted: true,
            timestamp: Date.now(),
            active_tab: {
              id: activeTab.id,
              title: activeTab.title,
              url: activeTab.url,
              windowId: activeTab.windowId
            },
            viewport: {},
            window_metrics: {},
            elements_count: 0,
            elements: []
          };
          if (includeTabs) restrictedPayload.tabs = tabsSummary;
          sendToPython(restrictedPayload);
          return;
        }

        // Tell content script to scan viewport elements (with JS-side timeout)
        const scanResult = await withTimeout(
          chrome.tabs.sendMessage(activeTab.id, {
            action: "SCAN_VIEWPORT",
            options: message.options || {}
          }),
          2500,
          "SCAN_VIEWPORT"
        );

        const payload = {
          action: "SCAN_VIEWPORT",
          requestId,
          status: "success",
          restricted: false,
          timestamp: Date.now(),
          active_tab: {
            id: activeTab.id,
            title: activeTab.title,
            url: activeTab.url,
            windowId: activeTab.windowId
          },
          viewport: scanResult ? scanResult.viewport : {},
          window_metrics: scanResult ? scanResult.window_metrics : {},
          elements_count: scanResult && scanResult.elements ? scanResult.elements.length : 0,
          elements: scanResult ? scanResult.elements : []
        };
        if (includeTabs) payload.tabs = tabsSummary;
        sendToPython(payload);
      } catch (err) {
        console.error("[Bridge Background] SCAN_VIEWPORT error:", err);
        sendToPython({
          action: "SCAN_VIEWPORT",
          requestId,
          status: "error",
          error: err.message
        });
      }
      break;
    }

    case "GET_PAGE_STATE":
    case "EXECUTE_BATCH":
    case "CLICK_ELEMENT":
    case "FILL_ELEMENT":
    case "SCROLL":
    case "HIGHLIGHT_ELEMENT":
    case "SET_WORKER_STATUS": {
      const isNotify = Boolean(message.notify) || !requestId;
      try {
        let tabId = message.tabId || message.tab_id || lastActiveTabId;
        if (!tabId) {
          const activeTab = await getActiveTab();
          tabId = activeTab ? activeTab.id : null;
        }

        if (!tabId) {
          if (!isNotify) {
            sendToPython({
              action,
              requestId,
              status: "error",
              error: "No target tab found."
            });
          }
          return;
        }

        // Detach debugger cleanly when worker stops
        if (action === "SET_WORKER_STATUS" && !message.is_working) {
          await detachDebugger(tabId);
        }

        const injected = await ensureContentScriptInjected(tabId);
        if (!injected) {
          if (!isNotify) {
            sendToPython({
              action,
              requestId,
              status: "skipped",
              reason: "restricted_or_uninjectable_tab"
            });
          }
          return;
        }

        // Trusted CDP click flow: attach debugger BEFORE measuring viewport rect
        if (action === "CLICK_ELEMENT") {
          const elementId = message.element_id || message.id;
          const attached = await ensureDebuggerAttached(tabId);
          if (attached) {
            const prep = await chrome.tabs.sendMessage(tabId, {
              action: "PREP_CLICK",
              element_id: elementId
            });
            if (prep && prep.status === "success" && typeof prep.x === "number" && typeof prep.y === "number") {
              const trustedOk = await dispatchTrustedClick(tabId, prep.x, prep.y, 1);
              if (trustedOk) {
                if (!isNotify) {
                  sendToPython({
                    action,
                    requestId,
                    status: "success",
                    element_id: elementId,
                    clicked: true,
                    trusted: true,
                    tag: prep.tag || "",
                    x: prep.x,
                    y: prep.y
                  });
                }
                return;
              }
            }
          }
          // Fallback to fixed synthetic executeClick if debugger could not attach (e.g. DevTools open)
        }

        // Trusted CDP clicks inside EXECUTE_BATCH when possible
        if (action === "EXECUTE_BATCH" && Array.isArray(message.steps)) {
          const attached = await ensureDebuggerAttached(tabId);
          if (attached) {
            const startState = await chrome.tabs.sendMessage(tabId, { action: "GET_PAGE_STATE" }).catch(() => null);
            const startUrl = startState && startState.url ? startState.url : null;
            const results = [];
            let abortedAt = null;
            for (let i = 0; i < message.steps.length; i++) {
              const step = message.steps[i] || {};
              if (i > 0 && startUrl) {
                const curState = await chrome.tabs.sendMessage(tabId, { action: "GET_PAGE_STATE" }).catch(() => null);
                if (curState && curState.url && curState.url !== startUrl) {
                  abortedAt = i;
                  break;
                }
              }
              try {
                if (step.op === "click") {
                  const prep = await chrome.tabs.sendMessage(tabId, {
                    action: "PREP_CLICK",
                    element_id: step.element_id
                  });
                  if (!prep || prep.status !== "success") {
                    throw new Error((prep && prep.error) || `PREP_CLICK failed for #${step.element_id}`);
                  }
                  const ok = await dispatchTrustedClick(tabId, prep.x, prep.y, 1);
                  if (!ok) {
                    const syn = await chrome.tabs.sendMessage(tabId, { action: "CLICK_ELEMENT", element_id: step.element_id });
                    results.push(syn);
                  } else {
                    results.push({ element_id: step.element_id, clicked: true, trusted: true, tag: prep.tag });
                  }
                } else if (step.op === "fill") {
                  const fillRes = await chrome.tabs.sendMessage(tabId, {
                    action: "FILL_ELEMENT",
                    element_id: step.element_id,
                    text: step.text || "",
                    clear: step.clear !== false,
                    submit: Boolean(step.submit)
                  });
                  results.push(fillRes);
                } else if (step.op === "scroll") {
                  const scrollRes = await chrome.tabs.sendMessage(tabId, {
                    action: "SCROLL",
                    direction: step.direction || "down",
                    amount: step.amount || 450
                  });
                  results.push(scrollRes);
                } else {
                  abortedAt = i;
                  break;
                }
              } catch (stepErr) {
                results.push({ error: stepErr.message, stepIndex: i });
                abortedAt = i;
                break;
              }
            }
            if (!isNotify) {
              sendToPython({
                action,
                requestId,
                status: abortedAt === null ? "success" : "partial",
                executed: results.length,
                aborted_at: abortedAt,
                trusted: true,
                results
              });
            }
            return;
          }
        }

        const result = await chrome.tabs.sendMessage(tabId, message);
        if (!isNotify) {
          sendToPython({
            action,
            requestId,
            status: "success",
            ...result
          });
        }
      } catch (err) {
        if (!isNotify) {
          sendToPython({
            action,
            requestId,
            status: "error",
            error: err.message
          });
        }
      }
      break;
    }

    default: {
      console.warn(`[Bridge Background] Unknown action received: ${action}`);
      sendToPython({
        action,
        requestId,
        status: "error",
        error: `Unknown action '${action}'`
      });
      break;
    }
  }
}

/**
 * Handle messages from extension popup
 */
chrome.runtime.onMessage.addListener((request, sender, sendResponse) => {
  if (request.type === "GET_BRIDGE_STATUS") {
    sendResponse({
      state: connectionState,
      wsUrl: currentWsUrl,
      lastActiveTabId
    });
    return true;
  }

  if (request.type === "TEST_SCAN") {
    (async () => {
      try {
        const activeTab = await getActiveTab();
        if (!activeTab) {
          sendResponse({ status: "error", error: "No active tab" });
          return;
        }
        await ensureContentScriptInjected(activeTab.id);
        const scan = await chrome.tabs.sendMessage(activeTab.id, { action: "SCAN_VIEWPORT" });
        sendResponse({ status: "success", activeTab, scan });
      } catch (err) {
        sendResponse({ status: "error", error: err.message });
      }
    })();
    return true; // Keep message channel open for async response
  }

  if (request.type === "TOGGLE_WORKER_GLOW") {
    (async () => {
      try {
        const activeTab = await getActiveTab();
        if (activeTab) {
          await ensureContentScriptInjected(activeTab.id);
          await chrome.tabs.sendMessage(activeTab.id, {
            action: "SET_WORKER_STATUS",
            is_working: request.is_working,
            message: request.message || "AI Worker Active"
          });
          sendResponse({ status: "success" });
        }
      } catch (err) {
        sendResponse({ status: "error", error: err.message });
      }
    })();
    return true;
  }

  if (request.type === "MANUAL_RECONNECT") {
    reconnectWebSocket();
    sendResponse({ status: "reconnecting" });
    return true;
  }
});

