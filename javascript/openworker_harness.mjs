// OpenWorker Harness SDK (github.com/andrewyng/openworker) running on Smarty Pants.
// npm install @openworkerai/harness-sdk ; export SMARTYPANTS_API_KEY=sp_live_...   (Node 20+)
import { resolve } from 'node:path';
import { Harness } from '@openworkerai/harness-sdk';

const harness = await Harness.start({ stateDir: resolve('.openworker-state'), sandbox: 'off' });
try {
  await harness.setModelProvider({
    name: 'SmartyPants',
    api: 'responses', // 'chat-completions' works too
    baseUrl: 'https://smartypants.network/v1',
    credentials: { apiKeyEnv: 'SMARTYPANTS_API_KEY', storage: 'memory' },
  });
  const agent = harness.createAgent({
    name: 'smartypants-agent-v1',
    instructions: 'Give concise, helpful answers.',
    defaultModel: { provider: 'SmartyPants', name: 'smartypants/gpt-oss-20b' },
    tools: [], planning: false, memory: false, scheduling: false,
  });
  const result = await (await agent.newSession()).run('Suggest three names for a file-organizing app.');
  console.log(result.status, result.finalOutput);
} finally {
  await harness.shutdown();
}
