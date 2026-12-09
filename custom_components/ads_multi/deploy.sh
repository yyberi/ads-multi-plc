#!/usr/bin/env bash

set -e

cd "$(dirname "$0")"

scp -r *.py manifest.json services.yaml strings.json translations frontend root@homeassistant.local:/homeassistant/custom_components/ads_multi
