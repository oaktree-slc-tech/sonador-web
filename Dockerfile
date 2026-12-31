# syntax = docker/dockerfile:experimental

# Stages:
#   python-base  Ubuntu, the system Python runtime and shared libraries
#   source       single checkout of the selected commit and its submodules
#   wheels       resolves and builds the complete Python wheel set
#   python-deps  python-base with the wheel set installed offline
#   assets       compiles the OHIF viewer and stylesheets, collects static files
#   (final)      python-deps, the application tree and the compiled assets


# Ubuntu 26.04 ships Python 3.14 and marks the system interpreter as externally
# managed (PEP 668), which blocks system-wide pip installs. This is a
# single-purpose application image, so allow pip to install into it.
#
# Ubuntu 24.04+ base images ship a default UID 1000 'ubuntu' user, so instead of
# creating a colliding user the account is renamed and pointed at the sonador home
# directory (the app runs as UID 1000 throughout); the useradd fallback covers any
# base that doesn't ship the user.
#
# libstdc++6 and zlib1g are linked by the Python extension modules. The other native
# libraries they need (libpq, librdkafka, image codecs) are bundled in the wheels.
# The upgrade applies Ubuntu updates published since the base image was built.
FROM ubuntu:26.04 AS python-base
ENV PIP_BREAK_SYSTEM_PACKAGES=1
ENV PIP_ROOT_USER_ACTION=ignore
RUN apt-get update \
  && apt-get upgrade -y --no-install-recommends \
  && apt-get install -y --no-install-recommends \
    ca-certificates libstdc++6 python3 python3-pip tzdata zlib1g \
  && rm -rf /var/lib/apt/lists/* \
  && ( usermod -l sonador -d /srv/www/sonador -s /bin/bash ubuntu \
       || useradd -Ms /bin/bash -u 1000 -d /srv/www/sonador sonador ) \
  && mkdir -p /srv/www/sonador/config /srv/www/sonador/docroot/static /srv/www/sonador/sonador \
  && chown -R 1000:1000 /srv/www/sonador


# Clone once, then export the application tree. The export leaves out Git metadata and the
# viewer source, which is compiled in the assets stage.
FROM ubuntu:26.04 AS source
ARG CI_COMMIT_SHA
RUN apt-get update \
  && apt-get install -y --no-install-recommends ca-certificates git \
  && rm -rf /var/lib/apt/lists/*
RUN --mount=type=secret,id=auto-devops-build-secrets . /run/secrets/auto-devops-build-secrets \
  && echo "Build container for Sonador $CI_COMMIT_SHA" \
  && git clone https://code.oak-tree.tech/oak-tree/medical-imaging/sonador.git /srv/source/sonador \
  && cd /srv/source/sonador && git checkout $CI_COMMIT_SHA \
  && git submodule update --init --recursive \
  && mkdir -p /srv/export && cp -a /srv/source/sonador /srv/export/sonador \
  && cd /srv/export/sonador \
  && rm -rf apps/visionaire/jslib/ohif \
  && find . \( -name .git -o -name .gitmodules -o -name .gitignore -o -name .gitattributes \
      -o -name node_modules \) -prune -exec rm -rf {} +


# Resolve the Python dependencies. confluent-kafka is only accepted as a published wheel,
# which bundles librdkafka: TLS and SASL PLAIN, SCRAM and OAUTHBEARER are supported, Kerberos
# (GSSAPI) is not. psycopg2-binary bundles libpq; 2.9.11 is the first release with Python
# 3.14 wheels.
FROM python-base AS wheels
COPY --from=source /srv/export/sonador/requirements.txt /tmp/sonador-wheels/requirements.txt
RUN printf '%s\n' "psycopg2-binary>=2.9.11" uvicorn > /tmp/sonador-wheels/requirements.image.txt \
  && python3 -m pip wheel --no-cache-dir --timeout 300 --only-binary=confluent-kafka \
    --wheel-dir /tmp/sonador-wheels \
    -r /tmp/sonador-wheels/requirements.txt -r /tmp/sonador-wheels/requirements.image.txt


# Some of the Acorn wheels carry the .git and .gitmodules files of their bundled submodules.
FROM python-base AS python-deps
RUN --mount=type=bind,from=wheels,source=/tmp/sonador-wheels,target=/tmp/sonador-wheels \
  python3 -m pip install --no-cache-dir --no-index --find-links=/tmp/sonador-wheels \
    --only-binary=:all: \
    -r /tmp/sonador-wheels/requirements.txt -r /tmp/sonador-wheels/requirements.image.txt \
  && python3 -m pip check \
  && find /usr/local/lib -name '.git*' -prune -exec rm -rf {} +


# Compile the viewer and the stylesheets. Node 22 LTS: Dart Sass (unpinned "^1.77.8" in
# package.json, used by `compile-scss`) requires Node >= 20.19 from 1.100.0 onward.
# build-essential is for the viewer packages which compile native modules on install.
FROM python-deps AS assets
RUN apt-get update \
  && apt-get install -y --no-install-recommends build-essential git \
  && rm -rf /var/lib/apt/lists/* \
  && python3 -m pip install --no-cache-dir "nodeenv>=1.9.1" \
  && mkdir -p /opt/nodejs /tmp/sonador-assets \
  && chown 1000:1000 /opt/nodejs /tmp/sonador-assets
COPY --from=source --chown=1000:1000 /srv/source/sonador/ /srv/www/sonador/sonador/
USER 1000
RUN nodeenv --force --node=22.23.3 /opt/nodejs/
ENV PATH=/opt/nodejs/bin:${PATH}
RUN npm install -g yarn@1.22.19 \
  && yarn config set @sonador:registry https://code.oak-tree.tech/api/v4/projects/335/packages/npm/ -g \
  && npm config set @sonador:registry https://code.oak-tree.tech/api/v4/projects/335/packages/npm/ -g \
  && cd /srv/www/sonador/sonador/ && npm install
RUN cd /srv/www/sonador/sonador/apps/visionaire/jslib/ohif \
  && yarn install --network-timeout 300000 && yarn build:package \
  && test -s platform/viewer/dist/index.umd.js \
  && mkdir -p /tmp/sonador-assets/ohif /srv/www/sonador/sonador/apps/visionaire/static/js/ohif \
  && cp -a platform/viewer/dist/. /tmp/sonador-assets/ohif/ \
  && cp -a /tmp/sonador-assets/ohif/. /srv/www/sonador/sonador/apps/visionaire/static/js/ohif/

# Settings require the site config and an existing STATIC_ROOT at import.
RUN cd /srv/www/sonador/sonador/ \
  && export SONADOR_SITECONFIG=/srv/www/sonador/sonador/config/sonador.site.config \
  && export DJANGO_SETTINGS_MODULE=sonador.settings \
  && python3 manage.py compile-scss \
  && test -s sonador/static/css/guru.admin.css \
  && test -s sonador/static/css/content.admin.css \
  && test -s sonador/static/css/sonador.admin.css \
  && python3 manage.py collectstatic --noinput \
  && test -s /srv/www/sonador/docroot/static/js/ohif/index.umd.js \
  && test -s /srv/www/sonador/docroot/static/css/sonador.admin.css \
  && mkdir -p /tmp/sonador-assets/css /tmp/sonador-assets/collected \
  && cp -a sonador/static/css/. /tmp/sonador-assets/css/ \
  && cp -a /srv/www/sonador/docroot/static/. /tmp/sonador-assets/collected/


FROM python-deps
ARG PYTHONUNBUFFERED=1
RUN apt-get update \
  && apt-get install -y --no-install-recommends sudo \
  && rm -rf /var/lib/apt/lists/*
COPY --from=source --chown=1000:1000 /srv/export/sonador/ /srv/www/sonador/sonador/
RUN cp /srv/www/sonador/sonador/config/entrypoint.sh /srv/www/sonador/entrypoint.sh \
  && chmod +x /srv/www/sonador/entrypoint.sh
COPY --from=assets --chown=1000:1000 /tmp/sonador-assets/ohif/ /srv/www/sonador/sonador/apps/visionaire/static/js/ohif/
COPY --from=assets --chown=1000:1000 /tmp/sonador-assets/css/ /srv/www/sonador/sonador/sonador/static/css/
COPY --from=assets --chown=1000:1000 /tmp/sonador-assets/collected/ /srv/www/sonador/docroot/static/

ARG CI_COMMIT_SHA
LABEL org.opencontainers.image.revision=${CI_COMMIT_SHA}

EXPOSE 8070
USER 1000

WORKDIR /srv/www/sonador
CMD /srv/www/sonador/entrypoint.sh
