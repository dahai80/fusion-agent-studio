import { fusionPreset } from '@fusion/web-ui/preset';
import type { Config } from 'tailwindcss';

// NOTE: `presets` (plural) is the Tailwind key; a singular `preset` key is
// silently dropped and the token colors never compile. (Upstream shell
// config carries the singular form — do not copy it.)
export default {
    presets: [fusionPreset as Config],
    // The shared @fusion/web-ui components ship as source (vendor/), so their
    // utility classes (e.g. StatusBadge's `w-2`, `gap-1.5`, `animate-pulse`)
    // are only generated if Tailwind scans them too.
    content: [
        './index.html',
        './src/**/*.{ts,tsx}',
        './vendor/@fusion/web-ui/src/**/*.{ts,tsx}',
    ],
} satisfies Config;
