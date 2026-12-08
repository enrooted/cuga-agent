import { SparklesIcon } from "lucide-react"
import { useTranslation } from "react-i18next"

import { cn } from "@/lib/utils"

/** The standing notice that the other party is an AI. Quiet, but always in view next to the input it describes. */
export function AiDisclosure({ id, className }: { id: string; className?: string }) {
  const { t } = useTranslation("common")
  return (
    <p id={id} className={cn("flex min-w-0 items-center gap-1.5 text-xs font-normal text-muted-foreground", className)}>
      <SparklesIcon aria-hidden className="size-3.5 shrink-0 text-primary-edge" />
      {t("aiDisclosure")}
    </p>
  )
}
