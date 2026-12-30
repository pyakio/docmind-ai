import React, { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { FiArrowLeft, FiCheck, FiEye, FiEyeOff, FiLock, FiAlertCircle } from "react-icons/fi";
import { FcGoogle } from "react-icons/fc";
import { toast } from "react-hot-toast";

import { authService } from "../features/auth/services/authService";
import { classifyRecoveryError } from "../features/auth/utils/recoveryError";

const GIS_SCRIPT_SRC = "https://accounts.google.com/gsi/client";
const GOOGLE_CLIENT_ID = (import.meta.env.VITE_GOOGLE_CLIENT_ID || "").trim();
let recoveryGisPromise = null;

function extractFragmentToken() {
  const hash = window.location.hash || "";
  const params = new URLSearchParams(hash.startsWith("#") ? hash.slice(1) : hash);
  const raw = (params.get("token") || "").trim();
  return raw;
}

function loadGoogleIdentityScript() {
  if (window.google?.accounts?.id) {
    return Promise.resolve(window.google.accounts.id);
  }
  if (recoveryGisPromise) {
    return recoveryGisPromise;
  }

  const existing = document.querySelector(`script[src="${GIS_SCRIPT_SRC}"]`);
  if (existing && (existing.dataset.gisStatus === "error" || existing.dataset.gisStatus === "loaded")) {
    existing.remove();
  }

  recoveryGisPromise = new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = GIS_SCRIPT_SRC;
    script.async = true;
    script.defer = true;
    script.dataset.gisStatus = "loading";

    const handleLoad = () => {
      script.removeEventListener("error", handleError);
      if (window.google?.accounts?.id) {
        script.dataset.gisStatus = "loaded";
        resolve(window.google.accounts.id);
      } else {
        script.dataset.gisStatus = "error";
        script.remove();
        recoveryGisPromise = null;
        reject(new Error("Google Identity Services did not initialize."));
      }
    };
    const handleError = () => {
      script.removeEventListener("load", handleLoad);
      script.dataset.gisStatus = "error";
      script.remove();
      recoveryGisPromise = null;
      reject(new Error("Failed to load Google Identity Services."));
    };

    script.addEventListener("load", handleLoad, { once: true });
    script.addEventListener("error", handleError, { once: true });
    document.head.appendChild(script);
  });

  return recoveryGisPromise;
}

function ResetPassword() {
  const [token, setToken] = useState("");
  const [tokenChecked, setTokenChecked] = useState(false);
  const [mode, setMode] = useState("password"); // "password" | "google"
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [errorMessage, setErrorMessage] = useState("");
  const [isTokenError, setIsTokenError] = useState(false);
  const [successMessage, setSuccessMessage] = useState("");
  const [gsiError, setGsiError] = useState("");
  const [isScriptLoading, setIsScriptLoading] = useState(false);

  const googleBtnRef = useRef(null);
  const tokenRef = useRef("");
  const googleInFlightRef = useRef(false);

  useEffect(() => {
    const extracted = extractFragmentToken();
    if (extracted) {
      setToken(extracted);
      tokenRef.current = extracted;
    }
    // Immediately strip token fragment from address bar and browser history
    if (window.location.hash) {
      window.history.replaceState(null, "", "/reset-password");
    }
    setTokenChecked(true);
  }, []);

  useEffect(() => {
    if (mode !== "google" || !token || successMessage || !GOOGLE_CLIENT_ID) {
      return undefined;
    }

    let cancelled = false;
    setGsiError("");
    setIsScriptLoading(true);

    loadGoogleIdentityScript()
      .then((googleAccountsId) => {
        if (cancelled || !googleAccountsId || !googleBtnRef.current) return;

        googleBtnRef.current.innerHTML = "";
        googleAccountsId.initialize({
          client_id: GOOGLE_CLIENT_ID,
          callback: async (response) => {
            if (cancelled || googleInFlightRef.current) return;
            const credential = response?.credential;
            if (typeof credential !== "string" || !credential.trim()) {
              setGsiError("Google did not return a valid ID token. Please try again.");
              return;
            }
            googleInFlightRef.current = true;
            setIsLoading(true);
            setErrorMessage("");
            setIsTokenError(false);
            try {
              const data = await authService.recoverGoogleAccount(
                tokenRef.current,
                credential.trim()
              );
              if (!cancelled) {
                setSuccessMessage(
                  data.message || "Google account linked successfully. You can now sign in with Google."
                );
              }
            } catch (err) {
              if (!cancelled) {
                const classified = classifyRecoveryError(err, "google");
                setErrorMessage(classified.message);
                setIsTokenError(classified.isTokenError);
              }
            } finally {
              googleInFlightRef.current = false;
              if (!cancelled) {
                setIsLoading(false);
              }
            }
          },
        });

        googleAccountsId.renderButton(googleBtnRef.current, {
          theme: "filled_black",
          size: "large",
          shape: "rectangular",
          text: "continue_with",
          width: 316,
        });
      })
      .catch(() => {
        if (!cancelled) {
          setGsiError("Unable to load Google Sign-In. Please check your network and try again.");
        }
      })
      .finally(() => {
        if (!cancelled) {
          setIsScriptLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [mode, token, successMessage]);

  const handlePasswordSubmit = async (e) => {
    e.preventDefault();
    setErrorMessage("");
    setIsTokenError(false);

    if (newPassword.length < 8 || newPassword.length > 128) {
      toast.error("Password must be between 8 and 128 characters.");
      return;
    }
    if (newPassword !== confirmPassword) {
      toast.error("Passwords do not match.");
      return;
    }

    setIsLoading(true);
    try {
      const data = await authService.resetPassword(token, newPassword);
      setNewPassword("");
      setConfirmPassword("");
      setSuccessMessage(data.message || "Your password has been updated. You can now sign in.");
    } catch (err) {
      const classified = classifyRecoveryError(err, "password");
      setErrorMessage(classified.message);
      setIsTokenError(classified.isTokenError);
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#212121] text-[#ECECEC] flex flex-col justify-between selection:bg-[#4E4E4E]">
      {/* Header */}
      <header className="w-full max-w-5xl mx-auto px-6 py-5 flex items-center justify-between">
        <Link to="/" className="flex items-center gap-2 text-sm font-semibold text-[#ECECEC]">
          <span className="w-6 h-6 rounded-md bg-[#2F2F2F] flex items-center justify-center text-xs text-[#ECECEC] font-bold">
            D
          </span>
          <span>DocMind</span>
        </Link>

        <Link
          to="/login"
          className="text-xs text-[#8E8EA0] hover:text-[#ECECEC] transition-colors flex items-center gap-1"
        >
          <FiArrowLeft />
          <span>Back to log in</span>
        </Link>
      </header>

      <main className="my-auto py-8 px-4 flex items-center justify-center">
        <div className="w-full max-w-[380px] bg-[#171717] border border-[#2F2F2F] rounded-2xl p-6 sm:p-8">
          {!tokenChecked ? (
            <p className="text-xs text-[#8E8EA0] text-center py-6">Validating recovery link...</p>
          ) : successMessage ? (
            <div className="text-center py-3 space-y-3">
              <div className="w-8 h-8 bg-[#2F2F2F] text-emerald-400 rounded-full flex items-center justify-center mx-auto text-sm">
                <FiCheck />
              </div>
              <h1 className="text-base font-semibold text-[#ECECEC]">Account recovered</h1>
              <p className="text-xs text-[#8E8EA0]">{successMessage}</p>
              <Link
                to="/login"
                className="inline-block w-full bg-[#ECECEC] hover:bg-white text-[#171717] font-semibold py-2.5 rounded-lg text-xs transition-colors mt-2"
              >
                Go to log in
              </Link>
            </div>
          ) : !token ? (
            <div className="text-center py-3 space-y-3">
              <div className="w-8 h-8 bg-[#2F2F2F] text-amber-400 rounded-full flex items-center justify-center mx-auto text-sm">
                <FiAlertCircle />
              </div>
              <h1 className="text-base font-semibold text-[#ECECEC]">Recovery link missing</h1>
              <p className="text-xs text-[#8E8EA0]">
                This recovery link is missing or incomplete. Please request a new link to continue.
              </p>
              <Link
                to="/forgot-password"
                className="inline-block w-full bg-[#ECECEC] hover:bg-white text-[#171717] font-semibold py-2.5 rounded-lg text-xs transition-colors mt-2"
              >
                Request new link
              </Link>
            </div>
          ) : (
            <>
              <h1 className="text-xl font-semibold text-[#ECECEC] tracking-tight">
                Recover your account
              </h1>
              <p className="text-xs text-[#8E8EA0] mt-1 mb-5">
                Set a new password or verify and link your Google account.
              </p>

              {/* Mode Switch */}
              <div className="grid grid-cols-2 gap-1 p-1 bg-[#212121] border border-[#2F2F2F] rounded-lg mb-5">
                <button
                  type="button"
                  disabled={isLoading}
                  onClick={() => {
                    setMode("password");
                    setErrorMessage("");
                    setIsTokenError(false);
                  }}
                  className={`py-1.5 text-xs font-medium rounded-md transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
                    mode === "password"
                      ? "bg-[#2F2F2F] text-[#ECECEC]"
                      : "text-[#8E8EA0] hover:text-[#ECECEC]"
                  }`}
                >
                  New password
                </button>
                <button
                  type="button"
                  disabled={isLoading}
                  onClick={() => {
                    setMode("google");
                    setErrorMessage("");
                    setIsTokenError(false);
                  }}
                  className={`py-1.5 text-xs font-medium rounded-md transition-colors cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed ${
                    mode === "google"
                      ? "bg-[#2F2F2F] text-[#ECECEC]"
                      : "text-[#8E8EA0] hover:text-[#ECECEC]"
                  }`}
                >
                  Link Google
                </button>
              </div>

              {errorMessage && (
                <div
                  role="alert"
                  className="mb-4 p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-xs text-red-300"
                >
                  <p>{errorMessage}</p>
                  {isTokenError && (
                    <Link
                      to="/forgot-password"
                      className="inline-block mt-1.5 text-[#ECECEC] underline hover:text-white"
                    >
                      Request a new recovery link
                    </Link>
                  )}
                </div>
              )}

              {mode === "password" ? (
                <form onSubmit={handlePasswordSubmit} className="space-y-4">
                  <div>
                    <label
                      htmlFor="reset-new-password"
                      className="block text-xs font-medium text-[#8E8EA0] mb-1.5"
                    >
                      New password
                    </label>
                    <div className="relative">
                      <FiLock className="absolute left-3 top-3 text-[#8E8EA0] text-sm" />
                      <input
                        id="reset-new-password"
                        type={showPassword ? "text" : "password"}
                        placeholder="8 to 128 characters"
                        value={newPassword}
                        onChange={(e) => setNewPassword(e.target.value)}
                        minLength={8}
                        maxLength={128}
                        className="w-full bg-[#212121] border border-[#2F2F2F] text-[#ECECEC] placeholder-[#8E8EA0] rounded-lg pl-9 pr-9 py-2 text-xs focus:outline-none focus:border-[#5E5E5E]"
                        required
                        autoFocus
                      />
                      <button
                        type="button"
                        onClick={() => setShowPassword(!showPassword)}
                        aria-label={showPassword ? "Hide password" : "Show password"}
                        aria-pressed={showPassword}
                        className="absolute right-3 top-2.5 text-[#8E8EA0] hover:text-[#ECECEC] cursor-pointer"
                      >
                        {showPassword ? <FiEyeOff className="text-sm" /> : <FiEye className="text-sm" />}
                      </button>
                    </div>
                  </div>

                  <div>
                    <label
                      htmlFor="reset-confirm-password"
                      className="block text-xs font-medium text-[#8E8EA0] mb-1.5"
                    >
                      Confirm password
                    </label>
                    <div className="relative">
                      <FiLock className="absolute left-3 top-3 text-[#8E8EA0] text-sm" />
                      <input
                        id="reset-confirm-password"
                        type={showPassword ? "text" : "password"}
                        placeholder="Re-enter your new password"
                        value={confirmPassword}
                        onChange={(e) => setConfirmPassword(e.target.value)}
                        minLength={8}
                        maxLength={128}
                        className="w-full bg-[#212121] border border-[#2F2F2F] text-[#ECECEC] placeholder-[#8E8EA0] rounded-lg pl-9 pr-3 py-2 text-xs focus:outline-none focus:border-[#5E5E5E]"
                        required
                      />
                    </div>
                  </div>

                  <button
                    type="submit"
                    disabled={isLoading || !newPassword || !confirmPassword}
                    className="w-full bg-[#ECECEC] hover:bg-white text-[#171717] font-semibold py-2.5 rounded-lg text-xs transition-colors cursor-pointer disabled:opacity-30 disabled:cursor-not-allowed mt-2"
                  >
                    {isLoading ? "Updating..." : "Update password"}
                  </button>
                </form>
              ) : (
                <div className="space-y-3">
                  <div className="flex items-center gap-2 text-xs text-[#8E8EA0]">
                    <FcGoogle className="text-base shrink-0" />
                    <span>
                      Sign in with the Google account matching your recovery email.
                      Only eligible legacy accounts requiring a password reset can link Google;
                      otherwise use &ldquo;New password&rdquo;.
                    </span>
                  </div>

                  {!GOOGLE_CLIENT_ID ? (
                    <div className="p-3 rounded-xl bg-[#212121] border border-[#2F2F2F] text-xs text-[#8E8EA0] leading-relaxed">
                      Google Sign-In is not configured. Set{" "}
                      <code className="text-[#ECECEC]">VITE_GOOGLE_CLIENT_ID</code> to enable
                      Google account recovery.
                    </div>
                  ) : (
                    <div className="flex flex-col items-center gap-2 pt-1">
                      <div
                        ref={googleBtnRef}
                        aria-disabled={isLoading ? "true" : "false"}
                        className={`min-h-[44px] flex items-center justify-center ${
                          isLoading ? "pointer-events-none opacity-60" : ""
                        }`}
                      />
                      {isScriptLoading && (
                        <p className="text-xs text-[#8E8EA0]">Loading Google Sign-In...</p>
                      )}
                      {gsiError && (
                        <p role="alert" className="text-xs text-red-400 text-center">{gsiError}</p>
                      )}
                      {isLoading && (
                        <p className="text-xs text-[#8E8EA0]">Verifying Google account...</p>
                      )}
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </main>

      <footer className="w-full max-w-5xl mx-auto px-6 py-4 text-center text-xs text-[#8E8EA0]">
        &copy; {new Date().getFullYear()} DocMind AI
      </footer>
    </div>
  );
}

export default ResetPassword;
