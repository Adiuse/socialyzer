Instagram Reel Analyzer — local UI v1

Install: bash install.sh (without sudo), from extracted archive.
Start: /mnt/oscartv-bitmagnet-disk/instagram-mcp/webui/start.sh
Open: http://127.0.0.1:8767/
Stop: Ctrl+C after any active job completes.

Stop the old reel_mcp serve and tunnel-client foreground processes first to avoid duplicated CPU/RAM and shared-cache access. No tunnel, OpenAI key or Model API is used. The existing MCP processing engine is imported directly, including its already installed proxy rotation patch; no MCP server needs to run. The only possible new dependency is Pillow (for contact sheets). Public link retrieval and model/cache downloads still need network access.

Reports are saved in reports/<job-id> on HDD; video cache and uploads retain the engine's TTL behavior. Reports persist; manually manage disk usage. ZIP includes text/JSON/SRT/frames/contact sheet but not the original video. Use separate report.md and contact_sheet.jpg when sharing with ChatGPT. Automatic clipboard is best-effort, manual copy is supported. Stage percentages are milestones rather than remaining-time estimates. Existing Whisper model and proxy settings are taken from env.sh. Maximum video duration and file size follow existing MCP settings. Local upload is subject to those limits. No external UI assets, no semantic AI or factual verification locally. Only one job at a time; don't run the separate MCP daemon simultaneously. No automatic startup, deletion UI, model switching or cancellation in v1. A cancelled process can leave a hidden .partial directory; after stopping the process, inspect it before removing. Public proxies may fail; login-walled or denied content is not fetched. Only use videos you have the right to process.
