import api from "../../../api/client";

export const authService = {
  async register(full_name, email, password, phone_number = null) {
    const response = await api.post("/auth/register", {
      full_name,
      email,
      password,
      phone_number,
    });
    return response.data;
  },

  async login(email, password) {
    const response = await api.post("/auth/login", {
      email,
      password,
    });
    return response.data;
  },

  async getCurrentUser() {
    const response = await api.get("/auth/me");
    return response.data;
  },

  async forgotPassword(email) {
    const response = await api.post("/auth/forgot-password", { email });
    return response.data;
  },

  async resetPassword(token, newPassword) {
    const response = await api.post("/auth/reset-password", {
      token,
      new_password: newPassword,
    });
    return response.data;
  },

  async recoverGoogleAccount(token, idToken) {
    if (!idToken || typeof idToken !== "string") {
      throw new Error("A valid Google ID token is required.");
    }
    const response = await api.post("/auth/recover-google", {
      token,
      id_token: idToken,
    });
    return response.data;
  },

  async loginWithGoogle(idToken) {
    if (!idToken || typeof idToken !== "string") {
      throw new Error("A valid Google ID token is required.");
    }
    const response = await api.post("/auth/google", { id_token: idToken });
    return response.data;
  },
};

export default authService;
