#!/usr/bin/env bash
set -x
set -e

export NODE_OPTIONS=--max-old-space-size=4096

cd /opt/open-webapp/

# The pnpm the webapp asks for (package.json engines.pnpm). A webapp that does not say
# gets pnpm 12, which its lockfile was last written with, rather than whatever is latest.
PNPM_VERSION=$(node -p "require('./package.json').engines?.pnpm || '12'")
npm install -g "pnpm@${PNPM_VERSION}"

pnpm install --frozen-lockfile
pnpm run build
pnpm run build-widgets

# Served for the webapp's update check (ui-updates.service)
cp src/version.json build/browser/
