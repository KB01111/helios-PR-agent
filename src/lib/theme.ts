import * as React from "react";
import type { Theme } from "./store";

const DARK_QUERY = "(prefers-color-scheme: dark)";

export function systemPrefersDark(): boolean {
  return typeof window !== "undefined" && window.matchMedia?.(DARK_QUERY).matches;
}

/** The concrete light/dark the user should see right now. */
export function resolveTheme(theme: Theme): "light" | "dark" {
  if (theme === "system") return systemPrefersDark() ? "dark" : "light";
  return theme;
}

/** Keep `<html>` in sync; the `dark` class drives the shadcn CSS variables. */
export function applyTheme(theme: Theme) {
  const resolved = resolveTheme(theme);
  const root = document.documentElement;
  root.classList.toggle("dark", resolved === "dark");
  root.style.colorScheme = resolved;
}

/** Applies the theme and follows the OS while `theme === "system"`. */
export function useThemeEffect(theme: Theme) {
  React.useEffect(() => {
    applyTheme(theme);
    if (theme !== "system") return;
    const mql = window.matchMedia(DARK_QUERY);
    const onChange = () => applyTheme("system");
    mql.addEventListener("change", onChange);
    return () => mql.removeEventListener("change", onChange);
  }, [theme]);
}

export const THEME_CYCLE: Theme[] = ["dark", "light", "system"];

export function nextTheme(theme: Theme): Theme {
  return THEME_CYCLE[(THEME_CYCLE.indexOf(theme) + 1) % THEME_CYCLE.length];
}

export function themeLabel(theme: Theme): string {
  if (theme === "system") return `System (${systemPrefersDark() ? "dark" : "light"})`;
  return theme === "dark" ? "Dark" : "Light";
}
