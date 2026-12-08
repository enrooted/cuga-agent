import { PaletteIcon } from "lucide-react"
import { useTheme } from "next-themes"
import { useTranslation } from "react-i18next"

import { Button } from "@/components/ui/button"
import {
  DropdownMenuGroup,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { THEMES, type Theme } from "@/lib/theme"

const LABEL_KEY: Record<Theme, string> = {
  light: "nav.themeLight",
  dark: "nav.themeDark",
  mixed: "nav.themeMixed",
  "super-dark": "nav.themeSuperDark",
}

/**
 * The theme radio group. The same group sits behind the theme button and in
 * the account menu, so it is a fragment for a DropdownMenuContent.
 */
export function ThemeRadioGroup() {
  const { t } = useTranslation()
  const { theme = "light", setTheme } = useTheme()
  return (
    <DropdownMenuGroup>
      <DropdownMenuLabel className="flex items-center gap-2">
        <PaletteIcon className="size-4" aria-hidden />
        {t("nav.theme")}
      </DropdownMenuLabel>
      <DropdownMenuRadioGroup value={theme} onValueChange={(v) => setTheme(String(v))}>
        {THEMES.map((value) => (
          <DropdownMenuRadioItem key={value} value={value}>
            {t(LABEL_KEY[value])}
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
    </DropdownMenuGroup>
  )
}

/**
 * Theme control: a ghost icon Button (palette) opening the four themes. The
 * choice is stored per browser (localStorage "cuga-chat-theme"). Under 768 px
 * only the account menu offers it, so callers hide this button there.
 */
export function ThemeToggle({ side = "bottom", className }: { side?: "bottom" | "right"; className?: string }) {
  const { t } = useTranslation()
  return (
    <DropdownMenu>
      <DropdownMenuTrigger render={<Button variant="ghost" size="icon" aria-label={t("nav.theme")} className={className} />}>
        <PaletteIcon />
      </DropdownMenuTrigger>
      <DropdownMenuContent side={side} align="end" className="w-44">
        <ThemeRadioGroup />
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
