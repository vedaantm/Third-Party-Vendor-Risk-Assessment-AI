import { NavLink, Route, Routes } from "react-router-dom";
import { useAuth } from "./auth/AuthProvider";
import EvaluatePage from "./pages/EvaluatePage";
import HistoryPage from "./pages/HistoryPage";
import JobPage from "./pages/JobPage";
import ReportPage from "./pages/ReportPage";

function navClass({ isActive }: { isActive: boolean }) {
  return isActive
    ? "rounded-md bg-slate-100 px-3 py-1.5 text-sm font-medium text-slate-900"
    : "rounded-md px-3 py-1.5 text-sm font-medium text-slate-600 hover:text-slate-900";
}

export default function App() {
  const auth = useAuth();
  return (
    <div className="min-h-screen">
      <header className="border-b border-slate-200 bg-white">
        <div className="mx-auto flex max-w-6xl items-center justify-between px-4 py-3">
          <span className="text-base font-semibold tracking-tight">VendorIQ</span>
          <nav className="flex gap-1">
            <NavLink to="/" end className={navClass}>
              Evaluate
            </NavLink>
            <NavLink to="/history" className={navClass}>
              History
            </NavLink>
            {auth && (
              <div className="ml-4 flex items-center gap-2 border-l border-slate-200 pl-4">
                <span className="text-sm text-slate-600">{auth.name}</span>
                <button
                  type="button"
                  onClick={auth.signOut}
                  className="rounded-md px-3 py-1.5 text-sm font-medium text-slate-600 hover:text-slate-900"
                >
                  Sign out
                </button>
              </div>
            )}
          </nav>
        </div>
      </header>
      <main className="mx-auto max-w-6xl px-4 py-8">
        <Routes>
          <Route path="/" element={<EvaluatePage />} />
          <Route path="/jobs/:jobId" element={<JobPage />} />
          <Route path="/history" element={<HistoryPage />} />
          <Route path="/evaluations/:evaluationId/report" element={<ReportPage />} />
          <Route path="*" element={<p className="text-slate-600">Page not found.</p>} />
        </Routes>
      </main>
    </div>
  );
}
