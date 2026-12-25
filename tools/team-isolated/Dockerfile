FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 git gh ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g @openai/codex@0.180.0 && npm cache clean --force \
 && codex --version && gh --version
USER node
WORKDIR /home/node
COPY pp-team.pyz /opt/pp-team.pyz
ENTRYPOINT ["python3","/opt/pp-team.pyz"]
CMD ["--limits"]
