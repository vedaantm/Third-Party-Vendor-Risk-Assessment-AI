import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { AuthProvider } from "./auth/AuthProvider";
import { createAuthClient } from "./auth/oidc";
// Self-hosted (OFL-1.1): no request leaves for a font service
import "@fontsource-variable/geist";
import "@fontsource-variable/geist-mono";
import "./index.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter>
      <AuthProvider client={createAuthClient()}>
        <App />
      </AuthProvider>
    </BrowserRouter>
  </StrictMode>,
);
