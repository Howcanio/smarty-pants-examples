// npm install openai ; export SOMENODES_API_KEY=sp_live_...
import OpenAI from 'openai';

const client = new OpenAI({ baseURL: 'https://api.somenodes.com/v1', apiKey: process.env.SOMENODES_API_KEY });
const reply = await client.chat.completions.create({
  model: 'somenodes/qwen3.5-9b',
  messages: [{ role: 'user', content: 'Say hello in five words.' }],
});
console.log(reply.choices[0].message.content);
