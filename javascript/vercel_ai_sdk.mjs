// npm install ai @ai-sdk/openai-compatible ; export SOMENODES_API_KEY=sp_live_...
import { generateText } from 'ai';
import { createOpenAICompatible } from '@ai-sdk/openai-compatible';

const smartypants = createOpenAICompatible({
  name: 'smartypants',
  baseURL: 'https://api.somenodes.com/v1',
  apiKey: process.env.SOMENODES_API_KEY,
});
const { text } = await generateText({ model: smartypants('somenodes/qwen3.5-9b'), prompt: 'Name three uses for embeddings.' });
console.log(text);
