/** The four themes of the root ai design reference, in the order the menu lists them. */
export const THEMES = ["light", "dark", "mixed", "super-dark"] as const
export type Theme = (typeof THEMES)[number]

/** localStorage key for the chosen theme. */
export const THEME_STORAGE_KEY = "cuga-chat-theme"

/** Light and Mixed have light content; Dark and Super dark have dark content. */
export function isDarkTheme(theme: string | undefined) {
  return theme === "dark" || theme === "super-dark"
}

/**
 * Earlier versions stored "system". The reference has no system theme, so
 * resolve it once, to Dark or Light, from the operating system setting.
 */
export function migrateStoredTheme() {
  try {
    const stored = localStorage.getItem(THEME_STORAGE_KEY)
    if (stored === null || (THEMES as readonly string[]).includes(stored)) return
    const prefersDark = window.matchMedia?.("(prefers-color-scheme: dark)").matches
    localStorage.setItem(THEME_STORAGE_KEY, prefersDark ? "dark" : "light")
  } catch {
    // Storage unavailable: next-themes falls back to the default theme.
  }
}
