import { mergeProps } from "@base-ui/react/merge-props"
import { useRender } from "@base-ui/react/use-render"
import { cva, type VariantProps } from "class-variance-authority"
import { cn } from "cn"

const badgeVariants = cva(
  "group/badge inline-flex h-5 w-fit shrink-0 items-center justify-center gap-1 overflow-hidden rounded-full border border-transparent px-2 py-0.5 text-xs font-medium whitespace-nowrap transition-all has-data-[icon=inline-end]:pr-1.5 has-data-[icon=inline-start]:pl-1.5 aria-invalid:border-destructive aria-invalid:ring-destructive/20 dark:aria-invalid:ring-destructive/40 [&>svg]:pointer-events-none [&>svg]:size-3!",
  {
    variants: {
      variant: {
        default: "border-primary-edge bg-primary text-primary-foreground [a]:hover:bg-primary/90",
        secondary:
          "bg-secondary text-secondary-foreground [a]:hover:bg-secondary/80",
        outline:
          "border-input text-foreground [a]:hover:bg-accent",
        ghost: "text-foreground hover:bg-accent",
        link: "text-link underline underline-offset-4",
        // Status: icon + label + tint. The colour sits on the icon and the
        // tint; the label stays in --foreground. Never colour alone.
        success: "bg-success-subtle text-foreground [&>svg]:text-success",
        warning: "bg-warning-subtle text-foreground [&>svg]:text-warning",
        destructive: "bg-destructive-subtle text-foreground [&>svg]:text-destructive",
        info: "bg-info-subtle text-foreground [&>svg]:text-info",
        neutral: "bg-muted text-foreground [&>svg]:text-muted-foreground",
        "not-reported":
          "border-dashed border-input bg-transparent text-muted-foreground [&>svg]:text-muted-foreground",
        // Versions, digests: mono, outline. Never shortened or reformatted.
        version: "border-input bg-transparent font-mono font-normal text-foreground",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
)

function Badge({
  className,
  variant = "default",
  render,
  ...props
}: useRender.ComponentProps<"span"> & VariantProps<typeof badgeVariants>) {
  return useRender({
    defaultTagName: "span",
    props: mergeProps<"span">(
      {
        className: cn(badgeVariants({ variant }), className),
      },
      props
    ),
    render,
    state: {
      slot: "badge",
      variant,
    },
  })
}

export { Badge, badgeVariants }
