ARG BASE
FROM ${BASE}
COPY service.js /app/service.js
ARG SLOT
ENV RELEASE_SLOT=${SLOT}
USER node
ENTRYPOINT ["node", "/app/service.js"]
