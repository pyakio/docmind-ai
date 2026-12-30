import React, { useEffect, useRef, useState } from "react";
import { FcGoogle } from "react-icons/fc";
import { FiX } from "react-icons/fi";

const GIS_SCRIPT_SRC = "https://accounts.google.com/gsi/client";
const GOOGLE_CLIENT_ID = (import.meta.env.VITE_GOOGLE_CLIENT_ID || "").trim();
let gisScriptPromise = null;

function loadGoogleIdentityScript() {
  if (window.google?.accounts?.id) {
    return Promise.resolve(window.google.accounts.id);
  }

  if (gisScriptPromise) {
    return gisScriptPromise;
  }

  const existing = document.querySelector(`script[src="${GIS_SCRIPT_SRC}"]`);
  if (existing) {
    const status = existing.dataset.gisStatus;
    if (status === "error" || status === "loaded") {
      // Remove stale/failed script elements so retries start a fresh request.
      existing.remove();
    } else {
      gisScriptPromise = new Promise((resolve, reject) => {
        const handleLoad = () => {
          existing.removeEventListener("error", handleError);
          if (window.google?.accounts?.id) {
            existing.dataset.gisStatus = "loaded";
            resolve(window.google.accounts.id);
          } else {
            existing.dataset.gisStatus = "error";
            existing.remove();
            gisScriptPromise = null;
            reject(new Error("Google Identity Services did not initialize."));
          }
        };
        const handleError = () => {
          existing.removeEventListener("load", handleLoad);
          existing.dataset.gisStatus = "error";
          existing.remove();
          gisScriptPromise = null;
          reject(new Error("Failed to load Google Identity Services."));
        };
        existing.addEventListener("load", handleLoad, { once: true });
        existing.addEventListener("error", handleError, { once: true });
      });
      return gisScriptPromise;
    }
  }

  gisScriptPromise = new Promise((resolve, reject) => {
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
        gisScriptPromise = null;
        reject(new Error("Google Identity Services did not initialize."));
      }
    };
    const handleError = () => {
      script.removeEventListener("load", handleLoad);
      script.dataset.gisStatus = "error";
      script.remove();
      gisScriptPromise = null;
      reject(new Error("Failed to load Google Identity Services."));
    };

    script.addEventListener("load", handleLoad, { once: true });
    script.addEventListener("error", handleError, { once: true });
    document.head.appendChild(script);
  });

  return gisScriptPromise;
}

export default function GoogleAccountModal({ isOpen, onClose, onCredential, isLoading }) {
  const buttonContainerRef = useRef(null);
  const onCredentialRef = useRef(onCredential);
  const isLoadingRef = useRef(Boolean(isLoading));
  const inFlightRef = useRef(false);
  const [gsiError, setGsiError] = useState("");
  const [isScriptLoading, setIsScriptLoading] = useState(false);

  useEffect(() => {
    onCredentialRef.current = onCredential;
  }, [onCredential]);

  useEffect(() => {
    isLoadingRef.current = Boolean(isLoading);
  }, [isLoading]);

  useEffect(() => {
    if (!isOpen || !GOOGLE_CLIENT_ID) {
      return undefined;
    }

    let cancelled = false;
    setGsiError("");
    setIsScriptLoading(true);

    loadGoogleIdentityScript()
      .then((googleAccountsId) => {
        if (cancelled || !googleAccountsId || !buttonContainerRef.current) return;

        buttonContainerRef.current.innerHTML = "";
        googleAccountsId.initialize({
          client_id: GOOGLE_CLIENT_ID,
          callback: async (response) => {
            if (cancelled || inFlightRef.current || isLoadingRef.current) return;
            const credential = response?.credential;
            if (typeof credential === "string" && credential.trim()) {
              inFlightRef.current = true;
              setGsiError("");
              try {
                await onCredentialRef.current(credential.trim());
              } finally {
                inFlightRef.current = false;
              }
            } else {
              setGsiError("Google did not return a valid ID token. Please try again.");
            }
          },
        });

        googleAccountsId.renderButton(buttonContainerRef.current, {
          theme: "filled_black",
          size: "large",
          shape: "rectangular",
          text: "continue_with",
          width: 320,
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
  }, [isOpen]);

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 bg-black/60 z-50 flex items-center justify-center p-4">
      <div className="w-full max-w-sm bg-[#171717] border border-[#2F2F2F] rounded-2xl p-6 relative text-[#ECECEC]">
        {/* Close Button */}
        <button
          type="button"
          onClick={onClose}
          disabled={isLoading}
          className="absolute right-4 top-4 p-1 text-[#8E8EA0] hover:text-[#ECECEC] rounded-md hover:bg-[#212121] transition-colors cursor-pointer"
        >
          <FiX className="text-base" />
        </button>

        {/* Google Header */}
        <div className="text-center mb-5">
          <FcGoogle className="text-2xl mx-auto mb-2" />
          <h3 className="text-base font-semibold text-[#ECECEC]">
            Sign in with Google
          </h3>
          <p className="text-xs text-[#8E8EA0] mt-0.5">
            Verify your Google account to continue to DocMind
          </p>
        </div>

        {!GOOGLE_CLIENT_ID ? (
          <div className="p-3 rounded-xl bg-[#212121] border border-[#2F2F2F] text-xs text-[#8E8EA0] leading-relaxed">
            Google Sign-In is not configured. Set{" "}
            <code className="text-[#ECECEC]">VITE_GOOGLE_CLIENT_ID</code> in the frontend
            environment and <code className="text-[#ECECEC]">GOOGLE_CLIENT_ID</code> on the
            backend to enable verified Google login.
          </div>
        ) : (
          <div className="flex flex-col items-center gap-3">
            <div
              ref={buttonContainerRef}
              aria-disabled={isLoading ? "true" : "false"}
              className={`min-h-[44px] flex items-center justify-center ${
                isLoading ? "pointer-events-none opacity-60" : ""
              }`}
            />
            {isScriptLoading && (
              <p className="text-xs text-[#8E8EA0]">Loading Google Sign-In...</p>
            )}
            {gsiError && (
              <p className="text-xs text-red-400 text-center">{gsiError}</p>
            )}
          </div>
        )}

        {isLoading && (
          <div className="mt-3 text-center text-xs text-[#8E8EA0]">
            Verifying Google credentials...
          </div>
        )}
      </div>
    </div>
  );
}
