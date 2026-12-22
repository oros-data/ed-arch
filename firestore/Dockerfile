FROM node:22-alpine

ARG FIREBASE_TOOLS_VERSION=14.27.0

# Firestore emulator needs a JRE; firebase-tools provides the official emulator + UI.
RUN apk add --no-cache openjdk21-jre-headless \
    && npm install -g --omit=dev --no-audit --no-fund firebase-tools@${FIREBASE_TOOLS_VERSION} \
    && npm cache clean --force \
    && rm -rf /tmp/* /root/.npm

USER node
ENV HOME=/home/node
WORKDIR /home/node/app

# Bake the emulator jar and UI into the image so startup needs no network.
RUN firebase setup:emulators:firestore && firebase setup:emulators:ui \
    && rm -f /home/node/.cache/firebase/emulators/*.zip

COPY --chown=node:node --chmod=755 firebase.json entrypoint.sh ./

# Pre-create the data dir owned by node so a fresh named volume is writable.
USER root
RUN mkdir -p /data && chown node:node /data
USER node

VOLUME /data
EXPOSE 8080 4000
ENTRYPOINT ["./entrypoint.sh"]
