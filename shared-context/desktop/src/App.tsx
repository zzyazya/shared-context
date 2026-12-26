import React from "react";
import { NotifierApp } from "./components/notifier/NotifierApp";
import { WorkbenchShell } from "./components/workbench/WorkbenchShell";
import { WorkbenchProvider } from "./core/workbench-context";
import { registerAllModules } from "./modules/register-all";

const isNotifierWindow =
  typeof window !== "undefined" &&
  new URLSearchParams(window.location.search).get("window") === "notifier";

if (!isNotifierWindow) {
  registerAllModules();
}

export function App() {
  if (isNotifierWindow) {
    return <NotifierApp />;
  }
  return (
    <WorkbenchProvider>
      <WorkbenchShell />
    </WorkbenchProvider>
  );
}

export default App;
