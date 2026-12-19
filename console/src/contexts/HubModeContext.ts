import type { HubDirectory } from "@/api/modules/hub";
import { createContext } from "react";

export const HubModeContext = createContext(false);

export const HubDirectoryContext = createContext<HubDirectory | undefined>(
  undefined,
);
