# `@agentlab/sdk`

Type-safe TypeScript SDK for AgentLab Full Harness (Node.js 18+, Edge runtimes, and browsers).

```bash
pnpm build       # compiles ESM JS + .d.ts into ./dist
pnpm typecheck
```

```ts
import { createHarnessClient } from '@agentlab/sdk'

const client = createHarnessClient({
  baseUrl: 'http://127.0.0.1:8000',
  apiKey: process.env.AGENTLAB_API_KEY,
})
```
