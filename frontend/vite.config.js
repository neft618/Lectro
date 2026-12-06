import { readFileSync } from 'node:fs';
import { defineConfig } from 'vite';

const root = new URL('./', import.meta.url);
const notices = [
  ['React Bits — DavidHDev/react-bits, 5427a690fb5f489113f83cbfbde0f29e7f345e0c', 'src/bits/LICENSE.md'],
  ['React', 'node_modules/react/LICENSE'],
  ['React DOM', 'node_modules/react-dom/LICENSE'],
  ['Scheduler', 'node_modules/scheduler/LICENSE'],
  ['Motion', 'node_modules/motion/LICENSE.md'],
  ['Framer Motion', 'node_modules/framer-motion/LICENSE.md'],
  ['Motion DOM', 'node_modules/motion-dom/LICENSE.md'],
  ['Motion Utils', 'node_modules/motion-utils/LICENSE.md'],
  ['Lucide React', 'node_modules/lucide-react/LICENSE'],
  ['IBM Plex Mono', 'node_modules/@fontsource/ibm-plex-mono/LICENSE'],
  ['Inter', 'node_modules/@fontsource-variable/inter/LICENSE'],
  ['tslib', 'node_modules/tslib/LICENSE.txt'],
];
const licenseBanner = notices.map(([label, path]) => {
  const license = readFileSync(new URL(path, root), 'utf8').trim();
  return `/*! ${label}\n${license}\n*/`;
}).join('\n');

export default defineConfig({
  esbuild: { jsx: 'automatic', legalComments: 'inline' },
  build: {
    target: 'es2020',
    cssCodeSplit: false,
    modulePreload: { polyfill: false },
    rollupOptions: {
      onwarn(warning, report) {
        // React Server Components directives are inert in this client-only entry.
        if (warning.code !== 'MODULE_LEVEL_DIRECTIVE' || !warning.message.includes('"use client"')) report(warning);
      },
      output: {
        inlineDynamicImports: true,
        entryFileNames: 'app.js',
        assetFileNames: ({ names }) => names.some(name => name.endsWith('.css')) ? 'app.css' : '[name][extname]',
        banner: licenseBanner,
      },
    },
  },
});
