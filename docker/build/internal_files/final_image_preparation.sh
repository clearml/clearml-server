#!/usr/bin/env bash
set -x
set -o errexit
set -o nounset
set -o pipefail

apt-get update -y
apt-get install -y python3-setuptools python3-dev build-essential nginx gettext vim curl

# Install the locked dependencies (apiserver/uv.lock, without the dev group) into
# the image's Python; uv itself is mounted only for the build (see the Dockerfile)
( cd /opt/clearml/apiserver && \
  UV_PROJECT_ENVIRONMENT=/usr/local \
  UV_PYTHON_DOWNLOADS=never \
  UV_NO_MANAGED_PYTHON=1 \
  UV_COMPILE_BYTECODE=1 \
  uv sync --locked --no-dev --no-install-project --no-cache )
( cd /opt/clearml && python3 -m apiserver.schema_cache_generator )
mkdir -p /opt/clearml/log
mkdir -p /opt/clearml/config
ln -svf /dev/stdout /var/log/nginx/access.log
ln -svf /dev/stderr /var/log/nginx/error.log
mv /tmp/internal_files/clearml.conf.template /etc/nginx/clearml.conf.template
mv /tmp/internal_files/clearml_subpath.conf.template /etc/nginx/clearml_subpath.conf.template

apt-get clean
