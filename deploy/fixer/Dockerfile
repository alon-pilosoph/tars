# The fixer's container (src/voice_assistant/fixer.py, docs/self-repair.md#the-fixer): only a base to run in. Each
# run mounts this machine's own programs (/usr, read-only), Claude Code as installed here, and TARS's Python
# environment (read-only), so nothing is stored twice on a small disk. The proxy, the fixer's only way out, runs
# from it too. Build on the machine TARS runs on:  docker build -t tars-fixer deploy/fixer
FROM debian:trixie-slim
COPY proxy.py /opt/fixer/proxy.py
