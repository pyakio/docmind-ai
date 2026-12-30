import React, { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useLocation } from "react-router-dom";
import { FiMail, FiLock, FiEye, FiEyeOff } from "react-icons/fi";
import { toast } from "react-hot-toast";

import { useAuth } from "../features/auth/context/useAuth";
import { shouldApplyLoginError } from "../features/auth/utils/recoveryError";
import SocialLoginButtons from "../features/auth/components/SocialLoginButtons";
import GoogleAccountModal from "../features/auth/components/GoogleAccountModal";

function Login() {
  const navigate = useNavigate();
  const location = useLocation();
  const { login, loginWithGoogle } = useAuth();

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [isGoogleModalOpen, setIsGoogleModalOpen] = useState(false);
  const [resetRequiredMessage, setResetRequiredMessage] = useState("");
  const isMountedRef = useRef(true);
  const activeSubmitIdRef = useRef(0);
  const noticeVersionRef = useRef(0);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const from = location.state?.from?.pathname || "/chat";

  const handleLoginSubmit = async (e) => {
    e.preventDefault();
    if (!email.trim() || !password) {
      toast.error("Please enter both email and password.");
      return;
    }

    const submitId = ++activeSubmitIdRef.current;
    const noticeVersion = ++noticeVersionRef.current;
    setIsLoading(true);
    setResetRequiredMessage("");

    try {
      await login(email.trim(), password);
      if (isMountedRef.current && submitId === activeSubmitIdRef.current) {
        navigate(from, { replace: true });
      }
    } catch (err) {
      if (
        !shouldApplyLoginError({
          isMounted: isMountedRef.current,
          submitId,
          activeSubmitId: activeSubmitIdRef.current,
          noticeVersion,
          currentNoticeVersion: noticeVersionRef.current,
        })
      ) {
        return;
      }
      const msg = err.message || "Invalid email or password";
      if (msg.toLowerCase().includes("password reset is required")) {
        setResetRequiredMessage(msg);
      }
      toast.error(msg);
    } finally {
      if (isMountedRef.current && submitId === activeSubmitIdRef.current) {
        setIsLoading(false);
      }
    }
  };

  const handleGoogleCredential = async (idToken) => {
    setIsLoading(true);

    try {
      await loginWithGoogle(idToken);
      if (isMountedRef.current) {
        setIsGoogleModalOpen(false);
        navigate(from, { replace: true });
      }
    } catch (err) {
      if (isMountedRef.current) {
        toast.error(err.message || "Google sign in failed");
      }
    } finally {
      if (isMountedRef.current) {
        setIsLoading(false);
      }
    }
  };

  return (
    <div className="min-h-screen bg-[#212121] text-[#ECECEC] flex flex-col justify-between selection:bg-[#4E4E4E]">
      {/* Top Header */}
      <header className="w-full max-w-5xl mx-auto px-6 py-5 flex items-center justify-between">
        <Link to="/" className="flex items-center gap-2 text-sm font-semibold text-[#ECECEC]">
          <span className="w-6 h-6 rounded-md bg-[#2F2F2F] flex items-center justify-center text-xs text-[#ECECEC] font-bold">
            D
          </span>
          <span>DocMind</span>
        </Link>

        <Link
          to="/"
          className="text-xs text-[#8E8EA0] hover:text-[#ECECEC] transition-colors"
        >
          Back to Home
        </Link>
      </header>

      {/* Main Container */}
      <main className="my-auto py-8 px-4 flex items-center justify-center">
        <div className="w-full max-w-[380px] bg-[#171717] border border-[#2F2F2F] rounded-2xl p-6 sm:p-8">
          <h1 className="text-xl font-semibold text-[#ECECEC] tracking-tight">
            Log in
          </h1>
          <p className="text-xs text-[#8E8EA0] mt-1 mb-6">
            Enter your credentials to access your documents.
          </p>

          {resetRequiredMessage && (
            <div className="mb-4 p-3 rounded-lg bg-amber-500/10 border border-amber-500/30 text-xs text-amber-200">
              <p>{resetRequiredMessage}</p>
              <Link
                to="/forgot-password"
                className="inline-block mt-1.5 text-[#ECECEC] font-medium underline hover:text-white"
              >
                Recover your account
              </Link>
            </div>
          )}

          <form onSubmit={handleLoginSubmit} className="space-y-4">
            {/* Email */}
            <div>
              <label className="block text-xs font-medium text-[#8E8EA0] mb-1.5">
                Email
              </label>
              <div className="relative">
                <FiMail className="absolute left-3 top-3 text-[#8E8EA0] text-sm" />
                <input
                  type="email"
                  placeholder="name@example.com"
                  value={email}
                  onChange={(e) => {
                    noticeVersionRef.current += 1;
                    setEmail(e.target.value);
                    setResetRequiredMessage("");
                  }}
                  className="w-full bg-[#212121] border border-[#2F2F2F] text-[#ECECEC] placeholder-[#8E8EA0] rounded-lg pl-9 pr-3 py-2 text-xs focus:outline-none focus:border-[#5E5E5E]"
                  required
                  autoFocus
                />
              </div>
            </div>

            {/* Password */}
            <div>
              <div className="flex items-center justify-between mb-1.5">
                <label className="block text-xs font-medium text-[#8E8EA0]">
                  Password
                </label>
                <Link
                  to="/forgot-password"
                  className="text-xs text-[#8E8EA0] hover:text-[#ECECEC] transition-colors"
                >
                  Forgot password?
                </Link>
              </div>
              <div className="relative">
                <FiLock className="absolute left-3 top-3 text-[#8E8EA0] text-sm" />
                <input
                  type={showPassword ? "text" : "password"}
                  placeholder="Password"
                  value={password}
                  onChange={(e) => {
                    noticeVersionRef.current += 1;
                    setPassword(e.target.value);
                    setResetRequiredMessage("");
                  }}
                  className="w-full bg-[#212121] border border-[#2F2F2F] text-[#ECECEC] placeholder-[#8E8EA0] rounded-lg pl-9 pr-9 py-2 text-xs focus:outline-none focus:border-[#5E5E5E]"
                  required
                />
                <button
                  type="button"
                  onClick={() => setShowPassword(!showPassword)}
                  className="absolute right-3 top-2.5 text-[#8E8EA0] hover:text-[#ECECEC] cursor-pointer"
                >
                  {showPassword ? <FiEyeOff className="text-sm" /> : <FiEye className="text-sm" />}
                </button>
              </div>
            </div>

            {/* Submit */}
            <button
              type="submit"
              disabled={isLoading || !email.trim() || !password}
              className="w-full bg-[#ECECEC] hover:bg-white text-[#171717] font-semibold py-2.5 rounded-lg text-xs transition-colors cursor-pointer disabled:opacity-30 disabled:cursor-not-allowed mt-2"
            >
              {isLoading ? "Signing in..." : "Continue"}
            </button>
          </form>

          <div className="relative my-5 flex items-center justify-center">
            <div className="w-full border-t border-[#2F2F2F]" />
            <span className="absolute bg-[#171717] px-2 text-[11px] text-[#8E8EA0]">
              OR
            </span>
          </div>

          <SocialLoginButtons onGoogleClick={() => setIsGoogleModalOpen(true)} />

          <div className="mt-6 text-center text-xs text-[#8E8EA0]">
            Don't have an account?{" "}
            <Link to="/register" className="text-[#ECECEC] font-medium hover:underline">
              Sign up
            </Link>
          </div>
        </div>
      </main>

      {/* Google Modal */}
      <GoogleAccountModal
        isOpen={isGoogleModalOpen}
        onClose={() => setIsGoogleModalOpen(false)}
        onCredential={handleGoogleCredential}
        isLoading={isLoading}
      />

      {/* Footer */}
      <footer className="w-full max-w-5xl mx-auto px-6 py-4 text-center text-xs text-[#8E8EA0]">
        &copy; {new Date().getFullYear()} DocMind AI
      </footer>
    </div>
  );
}

export default Login;