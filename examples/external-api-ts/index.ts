/**
 * Example 3: Consume AgentLab Full Harness from any external TypeScript / Node.js project.
 *
 * Requires Node.js 20+ and a running AgentLab server (or mounted FastAPI Harness service):
 *   AGENTLAB_SERVER=http://127.0.0.1:8000 AGENTLAB_API_KEY=agl_... \
 *     node --experimental-strip-types examples/external-api-ts/index.ts
 */
import { createHarnessClient } from '../../packages/sdk-ts/src/index.ts'

const client = createHarnessClient({
  baseUrl: process.env.AGENTLAB_SERVER ?? 'http://127.0.0.1:8000',
  apiKey: process.env.AGENTLAB_API_KEY,
})

async function main() {
  // 1. Discover runtime capabilities & tools
  const status = await client.status()
  console.log(`Connected to AgentLab Harness v${status.version} (${status.tools_count ?? 0} tools)`)

  // 2. Ask a governed question via Full Harness REST API
  const turn = await client.ask('列出当前可用数据源并执行受管汇总核查', { mode: 'governed' })
  console.log(`\n[Harness REST] session=${turn.session_id} tier=${turn.tier}`)
  console.log(turn.answer)

  // 3. Verify SHA-256 cryptographic seal
  const verify = await client.sessions.verify(turn.session_id)
  console.log(`[Seal Verified] ok=${verify.ok} artifacts=${verify.artifacts_total ?? 0}`)

  // 4. Call the same Harness through the OpenAI-compatible `/api/v1/chat/completions` gateway
  const completion = await client.openai.chatCompletions({
    model: 'agentlab-harness-governed',
    session_id: turn.session_id,
    messages: [{ role: 'user', content: '再次确认当前会话核心数值结论' }],
  })
  const choices = (completion.choices as Array<{ message?: { content?: string } }>) ?? []
  console.log('\n[OpenAI Compat /api/v1]', choices[0]?.message?.content ?? '')
}

main().catch((err) => {
  console.error(err)
  process.exit(1)
})
