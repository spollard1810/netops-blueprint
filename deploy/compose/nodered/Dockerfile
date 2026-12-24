# Node-RED with sign-in through Okta (OpenID Connect) and the e-mail node. Both are pinned here and nothing can be added from
# the editor (settings.js). Build context: this folder.
FROM nodered/node-red:5.0.12@sha256:00fffe22270e5d7428240f1ba249dcb5ef7559e2744ffe0878d6d5eb94d032c8
USER root
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt npm install --no-save --no-audit --no-fund --ignore-scripts \
      passport-openidconnect@0.1.2 node-red-node-email@5.5.3 > /dev/null \
 && rm -rf /root/.npm /data/* \
 && install -d -o node-red -g node-red /data/flows
COPY *.js netops/
USER node-red
ENTRYPOINT ["node", "node_modules/node-red/red.js", "--userDir", "/data", "--settings", "/usr/src/node-red/netops/settings.js"]
