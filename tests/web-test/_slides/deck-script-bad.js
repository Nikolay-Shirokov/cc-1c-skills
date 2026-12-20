// A script whose dynamic import path is computed at runtime: cannot be bundled into a single HTML file.
const p = window.__badPath;
await import(p);
