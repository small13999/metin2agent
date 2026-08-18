ARG GAME_IMAGE=metin2/game:40250
FROM ${GAME_IMAGE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 \
 && rm -rf /var/lib/apt/lists/*
