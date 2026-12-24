import React from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AppShell } from "./components/AppShell";
import { CatalogPage } from "./pages/CatalogPage";
import { ExplorerPage } from "./pages/ExplorerPage";
import { IntegrationsPage } from "./pages/IntegrationsPage";
import { QaStudioPage } from "./pages/QaStudioPage";
import { WorkbenchPage } from "./pages/WorkbenchPage";
import { PortalProvider } from "./state/PortalContext";

export const AppRoutes: React.FC = () => (
  <PortalProvider>
    <AppShell>
      <Routes>
        <Route path="/" element={<QaStudioPage />} />
        <Route path="/explorer" element={<ExplorerPage />} />
        <Route path="/catalog" element={<CatalogPage />} />
        <Route path="/integrations" element={<IntegrationsPage />} />
        <Route path="/workbench" element={<WorkbenchPage />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </AppShell>
  </PortalProvider>
);

export const App: React.FC = () => (
  <BrowserRouter>
    <AppRoutes />
  </BrowserRouter>
);

export default App;
