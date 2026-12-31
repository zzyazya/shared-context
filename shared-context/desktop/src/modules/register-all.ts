import { registerModule } from "@/core/module-registry";
import { briefModule } from "./brief";
import { changesModule } from "./changes";
import { designsModule } from "./designs";
import { docsModule } from "./docs";
import { hostBrokerModule } from "./host/broker";
import { inboxModule } from "./inbox";
import { insightsModule } from "./insights";
import { launcherModule } from "./launcher";
import { membersModule } from "./members";
import { methodsModule } from "./methods";
import { overviewModule } from "./overview";
import { servicesModule } from "./services";
import { agentsSettingsModule } from "./settings/agents";
import { generalSettingsModule } from "./settings/general";
import { modelsSettingsModule } from "./settings/models";
import { permissionsSettingsModule } from "./settings/permissions";
import { updatesSettingsModule } from "./settings/updates";
import { workspacesSettingsModule } from "./settings/workspaces";

let registered = false;

/**
 * Declarative module bootstrap.
 * Adding any future page only requires creating a module folder and adding
 * one `registerModule(...)` line here — the Activity Rail, Sidebar, Tabs,
 * Command Palette (Ctrl+K), and deep links update automatically.
 */
export function registerAllModules(): void {
  if (registered) return;
  registered = true;

  // Workspace
  registerModule(overviewModule);
  registerModule(launcherModule);
  registerModule(inboxModule);
  registerModule(changesModule);
  registerModule(designsModule);

  // Knowledge & Team
  registerModule(docsModule);
  registerModule(methodsModule);
  registerModule(briefModule);
  registerModule(membersModule);
  registerModule(insightsModule);

  // Local Control & Services
  registerModule(servicesModule);
  registerModule(generalSettingsModule);
  registerModule(agentsSettingsModule);
  registerModule(permissionsSettingsModule);
  registerModule(modelsSettingsModule);
  registerModule(workspacesSettingsModule);
  registerModule(updatesSettingsModule);

  // Host-only (auto-hidden when broker-host.json is absent)
  registerModule(hostBrokerModule);
}
