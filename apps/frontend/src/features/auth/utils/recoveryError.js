/**
 * Classify errors from /auth/reset-password and /auth/recover-google without
 * misreporting network/server/rate-limit outages as invalid recovery links
 * or exposing raw backend exception text.
 */
export function classifyRecoveryError(err, mode = "password") {
  const response = err?.response;
  if (!response) {
    return {
      message: "Unable to reach the server. Please check your connection and try again.",
      isTokenError: false,
    };
  }

  const status = response.status;
  const rawDetail = response?.data?.detail;
  const detail = typeof rawDetail === "string" && rawDetail.trim() ? rawDetail.trim() : "";

  if (status === 429) {
    return {
      message: detail || "Too many requests. Please wait a moment and try again.",
      isTokenError: false,
    };
  }

  if (status >= 500) {
    if (status === 503 && mode === "google" && detail) {
      return { message: detail, isTokenError: false };
    }
    return {
      message: "The server encountered an error. Please try again later.",
      isTokenError: false,
    };
  }

  if (status === 400) {
    return {
      message: detail || "Invalid or expired recovery link.",
      isTokenError: true,
    };
  }

  if (mode === "google" && (status === 401 || status === 403 || status === 409)) {
    return {
      message: detail || "Unable to link Google account. Please verify your Google account and try again.",
      isTokenError: false,
    };
  }

  return {
    message: "Unable to complete your request. Please try again.",
    isTokenError: false,
  };
}

/**
 * Determine whether an async login failure should update the UI notification state.
 */
export function shouldApplyLoginError({
  isMounted,
  submitId,
  activeSubmitId,
  noticeVersion,
  currentNoticeVersion,
}) {
  return (
    Boolean(isMounted) &&
    submitId === activeSubmitId &&
    noticeVersion === currentNoticeVersion
  );
}
