# Enrooted UI

Enrooted’s standalone React frontend serves Chat at `/chat` and agent administration at `/manage`. nginx serves the Vite bundle and streams requests to the API-only CUGA backend over the pod’s loopback interface. The browser signs in through CUGA and never receives the model API key or the OIDC client secret.

## Design

The UI follows the root ai design reference, revision 2. `src/index.css` holds the reference's production tokens unchanged.

- **Themes:** Light, Dark, Mixed (light content with navy chrome) and Super dark. Choose one from the palette button in the navigation rail or from the account menu. The choice is stored per browser. A stored "System" choice from earlier versions becomes Light or Dark once, from the operating system setting.
- **Colours:** components use only the token variables. Never hard-code a colour. Status is an icon, a label and a tint, never colour alone. Cyan (`--primary`) is for fills; interactive text uses `--link` and is underlined.
- **Type:** Poppins for headings, Lato for body text, buttons and navigation, JetBrains Mono for IDs, versions and code. All three are bundled.
- **Components:** Button adds `outline-destructive` for "Delete…" triggers; the filled `destructive` button appears only in the dialog that confirms. Badge adds `success`, `warning`, `destructive`, `info`, `neutral`, `not-reported` and `version`. Alert adds `success` and `warning`. Tabs use the line style.
- **Surfaces** are flat. Only menus, popovers, tooltips and toasts are raised, and only dialogs and sheets use the overlay shadow.
- **Focus** is a 2 px `--ring` outline with a 2 px offset on every interactive element.
- **Chrome:** elements with `data-chrome` (the title bar, the navigation rail, the conversation list and the mobile navigation sheet) take the navy tokens in the Mixed theme.

## Build and deploy

Follow the [Podman demo instructions](../../deployment/enrooted/demo-podman.md) to build the Hummingbird image, enable HTTPS, register the public sign-in callback and start the stack.

## Local frontend development

With Node 22.12+ or a supported newer version and a local CUGA API listening on port 7860, run:

```sh
cd apps/enrooted-ui
npm ci
npm run dev -- --host 127.0.0.1 --port 3002
```

Set `CUGA_URL` to change the development proxy target. Open `http://localhost:3002/chat`. Port 3002 is a trusted local development origin for CUGA. Use the HTTPS demo for sign-in and delegated evidence. Run `npm run build` to type-check and produce `dist/`.

The production image uses the Hummingbird Node builder and nginx runtime streams. Its default HTTP listener is pod-local on 7870. The demo mounts an additional HTTPS listener on 8444. Only the UI port is published.
