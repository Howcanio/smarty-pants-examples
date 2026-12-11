# pip install openai ; export SOMENODES_API_KEY=sp_live_...
import os
from openai import OpenAI

client = OpenAI(base_url="https://api.somenodes.com/v1", api_key=os.environ["SOMENODES_API_KEY"])
# Pick a model from https://api.somenodes.com/v1/models and check is_ready first.
reply = client.chat.completions.create(model="somenodes/qwen3.5-9b",
                                       messages=[{"role": "user", "content": "Say hello in five words."}])
print(reply.choices[0].message.content)
