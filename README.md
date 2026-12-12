# Comfy UI FatLabels

This is my first foray into making any sort of custom node for Comfy UI. As well as my first time putting anything on Github.

Install in the 'custom_nodes' folder in your Comfy UI install.

It's a super simple custom node for Comfy UI, to generate text, with a font size option. 

Useful for bigger labelling of nodes, helpful for wider screen captures or tutorials. Plus you can of course use the text within your generations.

![Screenshot of some FatLabels used to help label up a complex workflow.](https://aianimation.com/wp-content/uploads/2023/10/example-of-titles.jpg)

Simply search for Fat or Labels, or yes... that's right  FatLabels node, once it's installed. Write your text, choose a font size, link up an image preview or save image node and press generate.

![Screenshot of some FatLabels used to help label up a complex workflow.](https://aianimation.com/wp-content/uploads/2023/10/FatLabels-for-Comfy-UI-image-.jpg)



https://github.com/user-attachments/assets/efaf6eda-9a37-4317-9a07-8addc1799102
![image](https://github.com/user-attachments/assets/5d7e834a-b311-4d2b-a786-64232d6d3e30)


![image](https://github.com/user-attachments/assets/abd4416c-c1a7-40b6-a7e5-75d4bf35e66c)
![image](https://github.com/user-attachments/assets/1b3aaf53-0114-4f00-9c6f-2f3d5606bdac)

If I get time, I'll explore adding extra font option, colours etc.

We'll see.


## Custom LLM API (DeepSeek / Agnes)

Node id `CustomLLMAPI`, category `LLM/API`. Calls any OpenAI Chat or Anthropic Messages compatible endpoint and returns `text` plus `reasoning`.

Presets: DeepSeek, Agnes, CC Switch (local router at `127.0.0.1:15721`), WorkBuddy, Custom. `api_key` left empty falls back to `DEEPSEEK_API_KEY` / `AGNES_API_KEY` / `CCSWITCH_API_KEY` / `WORKBUDDY_TOKEN` / `LLM_API_KEY`, so keys never have to be saved into a workflow or into generated image metadata.

Inputs beyond text: `image` (image_0, single or a batch), `images` (autogrow slots image_1 ... image_8), `video` (evenly sampled frames), `audio` (16-bit PCM WAV). Anthropic Messages has no audio block, so audio requires the OpenAI Chat protocol.

`max_tokens` covers reasoning plus answer on models that think. Either set `thinking` to 关闭, or let the node retry once with a larger budget when the answer comes back empty or truncated.

`stream` (default on) reads SSE incrementally, which makes `timeout` the wait between chunks instead of the total request time.

The optional local gateway in `llm_bridge/server.py` exposes one OpenAI compatible address in front of an OpenAI/Anthropic upstream:

    python custom_nodes/ComfyUi-clh-Tool/llm_bridge/server.py

It reads `UPSTREAM_PROTOCOL`, `UPSTREAM_BASE`, `UPSTREAM_KEY` / `UPSTREAM_KEY_FILE`, `UPSTREAM_MODEL`, `BRIDGE_TOKEN`, `BRIDGE_LISTEN` from the environment. Point a node's `base_url` at `http://127.0.0.1:8787/v1`.
