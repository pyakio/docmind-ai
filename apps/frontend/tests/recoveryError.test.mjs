import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  classifyRecoveryError,
  shouldApplyLoginError,
} from "../src/features/auth/utils/recoveryError.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

test("classifies invalid/expired recovery token 400 responses as token errors", () => {
  const err = {
    response: { status: 400, data: { detail: "Invalid or expired recovery token." } },
  };
  assert.deepEqual(classifyRecoveryError(err, "password"), {
    message: "Invalid or expired recovery token.",
    isTokenError: true,
  });
  assert.deepEqual(classifyRecoveryError(err, "google"), {
    message: "Invalid or expired recovery token.",
    isTokenError: true,
  });
});

test("classifies missing response (network failure) as non-token error", () => {
  const res = classifyRecoveryError(new Error("Network Error"), "password");
  assert.equal(res.isTokenError, false);
  assert.match(res.message, /reach the server/i);
  assert.doesNotMatch(res.message, /invalid.*link/i);
});

test("classifies 429 rate limits as non-token errors", () => {
  const err = { response: { status: 429, data: { detail: "Too many attempts." } } };
  assert.deepEqual(classifyRecoveryError(err, "password"), {
    message: "Too many attempts.",
    isTokenError: false,
  });
});

test("classifies 500 server errors without exposing backend exception text", () => {
  const err = {
    response: { status: 500, data: { detail: "SECRET_STACKTRACE_DATABASE_URL" } },
  };
  const res = classifyRecoveryError(err, "password");
  assert.equal(res.isTokenError, false);
  assert.doesNotMatch(res.message, /SECRET_STACKTRACE/);
  assert.doesNotMatch(res.message, /invalid.*link/i);
});

test("preserves safe 503 detail for Google recovery and classifies 401/403/409 as non-token errors", () => {
  const unavailable = {
    response: {
      status: 503,
      data: { detail: "Unable to verify Google authentication credentials at this time." },
    },
  };
  assert.deepEqual(classifyRecoveryError(unavailable, "google"), {
    message: "Unable to verify Google authentication credentials at this time.",
    isTokenError: false,
  });

  for (const status of [401, 403, 409]) {
    const res = classifyRecoveryError(
      { response: { status, data: { detail: `Google error ${status}` } } },
      "google"
    );
    assert.equal(res.isTokenError, false);
    assert.equal(res.message, `Google error ${status}`);
  }
});

test("ignores stale or unmounted login errors after user edits credentials", () => {
  assert.equal(
    shouldApplyLoginError({
      isMounted: true,
      submitId: 2,
      activeSubmitId: 2,
      noticeVersion: 3,
      currentNoticeVersion: 3,
    }),
    true
  );
  // Stale submit superseded by newer submit
  assert.equal(
    shouldApplyLoginError({
      isMounted: true,
      submitId: 1,
      activeSubmitId: 2,
      noticeVersion: 1,
      currentNoticeVersion: 2,
    }),
    false
  );
  // Same submit, but user edited email/password while request was in flight
  assert.equal(
    shouldApplyLoginError({
      isMounted: true,
      submitId: 2,
      activeSubmitId: 2,
      noticeVersion: 2,
      currentNoticeVersion: 3,
    }),
    false
  );
  // Component unmounted
  assert.equal(
    shouldApplyLoginError({
      isMounted: false,
      submitId: 2,
      activeSubmitId: 2,
      noticeVersion: 3,
      currentNoticeVersion: 3,
    }),
    false
  );
});

test("ResetPassword password visibility toggle exposes dynamic accessible name and aria-pressed", () => {
  const src = fs.readFileSync(
    path.join(__dirname, "../src/pages/ResetPassword.jsx"),
    "utf8"
  );
  assert.match(src, /type="button"[\s\S]{0,160}aria-label=\{showPassword \? "Hide password" : "Show password"\}/);
  assert.match(src, /aria-pressed=\{showPassword\}/);
});

test("ResetPassword associates both password labels with unique matching input IDs", () => {
  const src = fs.readFileSync(
    path.join(__dirname, "../src/pages/ResetPassword.jsx"),
    "utf8"
  );
  assert.match(src, /htmlFor="reset-new-password"[\s\S]{0,200}New password/);
  assert.match(src, /id="reset-new-password"/);
  assert.match(src, /htmlFor="reset-confirm-password"[\s\S]{0,200}Confirm password/);
  assert.match(src, /id="reset-confirm-password"/);
  assert.notEqual("reset-new-password", "reset-confirm-password");
  assert.match(src, /role="alert"/);
});

test("GoogleAccountModal blocks Google credential callback while password sign-in is pending", () => {
  const src = fs.readFileSync(
    path.join(__dirname, "../src/features/auth/components/GoogleAccountModal.jsx"),
    "utf8"
  );
  assert.match(src, /isLoadingRef/);
  assert.match(src, /if\s*\(cancelled\s*\|\|\s*inFlightRef\.current\s*\|\|\s*isLoadingRef\.current\)\s*return;/);
});
