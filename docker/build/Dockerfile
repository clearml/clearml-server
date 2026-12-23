# The ClearML server image (apiserver, fileserver and webserver).
#
# By default the webapp is the public clearml-web. A build can swap in its own
# parts with named build contexts, each of which replaces the stage of that name:
#   --build-context webapp_source=<dir>   the webapp checkout to build
#   --build-context webapp_overlay=<dir>  files added to the built webapp, e.g.
#                                         onboarding.json, server_changes.json, tips-images/
#   --build-context server_overlay=<dir>  files added to /opt/clearml, e.g.
#                                         entrypoint.d/<server type>.sh hooks (see entrypoint.sh)

FROM node:24-bookworm-slim AS webapp_clone
ARG CLEARML_WEB_GIT_URL=https://github.com/clearml/clearml-web.git
RUN apt-get update && apt-get install -y git && \
    git clone --depth 1 ${CLEARML_WEB_GIT_URL} /opt/open-webapp && \
    rm -rf /opt/open-webapp/.git

FROM scratch AS webapp_source
COPY --from=webapp_clone /opt/open-webapp/ /

# Empty unless supplied with --build-context
FROM scratch AS webapp_overlay
FROM scratch AS server_overlay

FROM node:24-bookworm-slim AS webapp_builder
USER root
COPY --from=webapp_source / /opt/open-webapp/
COPY --chmod=744 docker/build/internal_files/build_webapp.sh /tmp/internal_files/
RUN /bin/bash -c '/tmp/internal_files/build_webapp.sh'
COPY --from=webapp_overlay / /opt/open-webapp/build/browser/

FROM python:3.11-slim-bookworm
COPY --chmod=744 docker/build/internal_files/entrypoint.sh /opt/clearml/
COPY --chmod=744 docker/build/internal_files/update_from_env.py /opt/clearml/utilities/
COPY --chmod=744 docker/build/internal_files/merge_onboarding_files.py /opt/clearml/utilities/
COPY fileserver /opt/clearml/fileserver/
COPY apiserver /opt/clearml/apiserver/

COPY --chmod=744 docker/build/internal_files/final_image_preparation.sh /tmp/internal_files/
COPY docker/build/internal_files/clearml.conf.template /tmp/internal_files/
COPY docker/build/internal_files/clearml_subpath.conf.template /tmp/internal_files/
# uv is mounted for this step only, so it does not stay in the image
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.4,source=/uv,target=/usr/local/bin/uv \
    /bin/bash -c '/tmp/internal_files/final_image_preparation.sh'

COPY --from=server_overlay / /opt/clearml/
COPY --from=webapp_builder /opt/open-webapp/build/browser /usr/share/nginx/html
COPY --from=webapp_builder /opt/open-webapp/dist/report-widgets/browser /usr/share/nginx/widgets

EXPOSE 8080
EXPOSE 8008
EXPOSE 8081

ARG VERSION
ARG BUILD
ENV CLEARML_SERVER_VERSION=${VERSION}
ENV CLEARML_SERVER_BUILD=${BUILD}

WORKDIR /opt/clearml/
ENTRYPOINT ["/opt/clearml/entrypoint.sh"]
