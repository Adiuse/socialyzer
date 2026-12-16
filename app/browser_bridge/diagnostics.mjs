const SAFE_CODE = /^browser_[a-z0-9_]{1,48}$/;
const SAFE_STAGE = /^[a-z0-9_]{1,48}$/;
const SAFE_ERROR_TYPES = new Set(["Error", "TypeError", "ReferenceError", "SyntaxError", "ProtocolError", "TimeoutError", "NetworkError", "TargetCloseError", "AbortError", "SecurityError"]);

export function fail(code, stage = null) {
  const error = new Error(code);
  error.code = code;
  if (typeof stage === "string" && SAFE_STAGE.test(stage)) error.stage = stage;
  throw error;
}

export function safeCode(error, action = "unknown") {
  if (typeof error?.code === "string" && SAFE_CODE.test(error.code)) return error.code;
  const message = String(error?.message || "");
  if (error?.name === "TargetCloseError") return "browser_session_lost";
  if (error?.name === "ProtocolError") return "browser_cdp_error";
  if (error?.name === "NetworkError") return "browser_network_error";
  if (/target closed|session closed|connection closed|websocket.*closed|browser disconnected/i.test(message)) return "browser_session_lost";
  if (/execution context was destroyed|cannot find context with specified id|context.*destroyed/i.test(message)) return "browser_execution_context_lost";
  if (/frame was detached|detached frame|navigating frame was detached/i.test(message)) return "browser_frame_detached";
  if (error?.name === "TimeoutError" || /\btimeout\b|timed out/i.test(message)) return "browser_timeout";
  if (/failed to fetch|networkerror|net::err_|network request failed|fetch failed/i.test(message)) return "browser_network_error";
  if (/response too large/i.test(message)) return "browser_response_too_large";
  if (/profile mismatch/i.test(message)) return "browser_profile_mismatch";
  if (/profile.*unverified/i.test(message)) return "browser_profile_unverified";
  if (/login required|not logged in/i.test(message)) return "browser_not_logged_in";
  if (/connect|devtoolsactiveport|remote debugging|permission/i.test(message) || action === "open_instagram") return "browser_connection_unavailable";
  return "browser_transport_error";
}

export function safeErrorType(error) {
  return typeof error?.name === "string" && SAFE_ERROR_TYPES.has(error.name) ? error.name : "UnknownError";
}

export function safeStage(error, action = "unknown") {
  if (typeof error?.stage === "string" && SAFE_STAGE.test(error.stage)) return error.stage;
  if (action === "fetch") return "page_fetch";
  if (action === "viewer_id") return "viewer_identity";
  if (action === "open_instagram") return "browser_connect";
  if (action === "status") return "status";
  return "bridge";
}
