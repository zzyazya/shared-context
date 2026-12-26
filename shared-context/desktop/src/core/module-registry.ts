import { SECTION_ORDER, type AppCapabilities, type CommandContribution, type ModuleSection, type WorkbenchModule } from "./module-types";

class ModuleRegistry {
  private modules = new Map<string, WorkbenchModule>();

  register(mod: WorkbenchModule): void {
    this.modules.set(mod.id, mod);
  }

  get(id: string): WorkbenchModule | undefined {
    return this.modules.get(id);
  }

  all(): WorkbenchModule[] {
    return Array.from(this.modules.values()).sort((a, b) => a.order - b.order);
  }

  visible(caps: AppCapabilities): WorkbenchModule[] {
    return this.all().filter((mod) => (mod.visibility ? mod.visibility(caps) : true));
  }

  grouped(caps: AppCapabilities): Array<{ section: ModuleSection; modules: WorkbenchModule[] }> {
    const list = this.visible(caps);
    return SECTION_ORDER.map((section) => ({
      section,
      modules: list.filter((m) => m.section === section),
    })).filter((g) => g.modules.length > 0);
  }

  rail(caps: AppCapabilities): WorkbenchModule[] {
    return this.visible(caps).filter((m) => m.showInRail);
  }

  commands(caps: AppCapabilities): Array<{ moduleId: string; command: CommandContribution }> {
    const out: Array<{ moduleId: string; command: CommandContribution }> = [];
    for (const mod of this.visible(caps)) {
      for (const cmd of mod.commands ?? []) {
        if (!cmd.when || cmd.when(caps)) {
          out.push({ moduleId: mod.id, command: cmd });
        }
      }
    }
    return out;
  }
}

export const moduleRegistry = new ModuleRegistry();

export function registerModule(mod: WorkbenchModule): void {
  moduleRegistry.register(mod);
}
