# Node-RED with what package.json adds: the sign-in with Okta (OpenID Connect) and the e-mail block. package-lock.json pins both
# with all they need; `npm ci` takes exactly that, and nothing can be added from the editor (settings.js). The override in
# package.json only names what the e-mail block brings along: without it `npm ci` refuses the lock. Build context: this folder.
FROM nodered/node-red:5.0.12@sha256:00fffe22270e5d7428240f1ba249dcb5ef7559e2744ffe0878d6d5eb94d032c8
USER root
COPY package.json package-lock.json netops/
RUN --mount=type=secret,id=company-ca,target=/etc/ssl/certs/ca-certificates.crt \
    cd netops && NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt \
      npm ci --omit=dev --ignore-scripts --no-audit --no-fund > /dev/null \
 && rm -rf /data/.npm /data/* \
 && install -d -o node-red -g node-red /data/flows
COPY *.js start.sh netops/
USER node-red
ENTRYPOINT ["sh", "netops/start.sh"]
