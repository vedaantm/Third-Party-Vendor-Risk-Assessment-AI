import { Link, NavLink, Route, Routes, useLocation } from "react-router-dom";
import { useAuth } from "./auth/AuthProvider";
import { isPublicPath } from "./auth/oidc";
import { LogoMark } from "./components/Icons";
import EvaluatePage from "./pages/EvaluatePage";
import HistoryPage from "./pages/HistoryPage";
import JobPage from "./pages/JobPage";
import PortalPage from "./pages/PortalPage";
import ReportPage from "./pages/ReportPage";

function navClass({ isActive }: { isActive: boolean }) {
  return `rounded-md px-3 py-1.5 text-sm font-medium transition-colors ${
    isActive ? "bg-gray-100 text-gray-1000" : "text-gray-900 hover:bg-gray-100 hover:text-gray-1000"
  }`;
}

/** Up to two initials, for the avatar beside the user's name. */
export function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  const letters = parts.length > 1 ? [parts[0]![0], parts[parts.length - 1]![0]] : [parts[0]?.[0]];
  return letters.filter(Boolean).join("").toUpperCase();
}

function NotFound() {
  return (
    <div className="mx-auto max-w-md py-16 text-center">
      <p className="font-mono text-13 text-gray-900">404</p>
      <h1 className="page-title mt-2">Page not found.</h1>
      <Link to="/" className="btn-secondary mt-6">
        Go to Evaluate
      </Link>
    </div>
  );
}

export default function App() {
  const auth = useAuth();
  const location = useLocation();
  // The vendor portal has its own page and no app navigation (ADR 0052)
  if (isPublicPath(location.pathname)) return <PortalPage />;
  return (
    <div className="flex min-h-screen flex-col">
      <header className="sticky top-0 z-30 border-b border-gray-400 bg-background-100/85 backdrop-blur">
        <div className="mx-auto flex h-14 max-w-6xl items-center gap-3 px-4 sm:gap-6 sm:px-6">
          <Link to="/" className="flex items-center gap-2 rounded-md text-[15px] font-semibold tracking-tight text-gray-1000">
            <LogoMark />
            <span className="sr-only sm:not-sr-only">VendorIQ</span>
          </Link>
          <nav aria-label="Main" className="flex gap-1">
            <NavLink to="/" end className={navClass}>
              Evaluate
            </NavLink>
            <NavLink to="/history" className={navClass}>
              History
            </NavLink>
          </nav>
          {auth && (
            <div className="ml-auto flex items-center gap-2 sm:gap-3">
              <span
                aria-hidden="true"
                className="hidden h-7 w-7 items-center sm:flex justify-center rounded-full border border-gray-400 bg-gray-100 text-xs font-medium text-gray-1000"
              >
                {initials(auth.name)}
              </span>
              <span className="hidden text-sm text-gray-1000 sm:inline">{auth.name}</span>
              <button type="button" onClick={auth.signOut} className="btn-tertiary btn-sm">
                Sign out
              </button>
            </div>
          )}
        </div>
      </header>
      <main className="mx-auto w-full max-w-6xl flex-1 px-4 py-8 sm:px-6 sm:py-10">
        <Routes>
          <Route path="/" element={<EvaluatePage />} />
          <Route path="/jobs/:jobId" element={<JobPage />} />
          <Route path="/history" element={<HistoryPage />} />
          <Route path="/evaluations/:evaluationId/report" element={<ReportPage />} />
          <Route path="*" element={<NotFound />} />
        </Routes>
      </main>
      {/* Required by the Llama 4 Community License (the injection check, ADR 0046) */}
      <footer className="border-t border-gray-400 px-4 py-4 text-center text-xs text-gray-900">
        Built with Llama
      </footer>
    </div>
  );
}
